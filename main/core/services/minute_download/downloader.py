"""盘中分钟数据下载器（7709 直连，只服务当前实盘会话的标的）。

职责：计划（缺日）→ 分页拉取 → 写自有存储 → 登记覆盖台账；带全局限频、
失败退避重试、主站隔离切换与可随时停止的后台线程。

生命周期：由实盘会话 ``start_session`` 启动、``stop_session`` 停止（接线在
下一步落地）；本模块自身也可独立 ``start()/stop()``。

增量与缺日口径复用 ``kline_coverage_ledger``（source=``tdx7709``）。注意该
台账以文件指纹判断可信度，而分钟存储没有「单一来源文件」语义，因此这里
只复用其**日期段存储/合并**规则，缺日由 :func:`planned_missing_days` 按
覆盖段与 ``trading_days`` 计算，不依赖指纹。

今天的覆盖不在盘中登记：每次轮询都会抓最新一页，收盘后（>=15:00）才把
当日记为已覆盖，避免把「只抓到下午」误当成整日完整。
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta
from typing import Callable, Deque, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from core.services import kline_coverage_ledger as ledger
from core.engine.live.minute_labels import (
    audit_day, fold_lunch_labels, label_of, labels_between,
)

from .hosts import HostPool, load_host_pool
from .protocol import (
    MAX_PAGE, BarRecord, normalize_code, records_to_bars,
)
from .store import MinuteStore, normalize_bar_time
from .tiers import (
    T1_INTERVAL_SECONDS, TIER_T0, TIER_T1, TIER_T2, tier_plan,
)

logger = logging.getLogger(__name__)

SOURCE = "tdx7709"
PERIOD = "1m"
DEFAULT_LOOKBACK_TRADING_DAYS = 15
#: 收盘后（含边界）才把当天登记为已覆盖。
_CLOSE_TIME = dt_time(15, 0)
#: 缺根台账扫描时点：收盘清扫之后（当日 1m 已全部落库）。盘后补全开启时
#: 由 ``gap_scan_time`` 后移到补全结束之后（见 ``MinuteDownloadService.__init__``）。
_GAP_SCAN_TIME = dt_time(15, 5)
#: t2（1d/1w/1mon）盘前预拉窗口：只在该区间拉一根当日数据（14:50 判定价不受
#: 影响，见 0025 方案 §5.1 R1，故不做 60 秒级升级）。
_T2_PRECLOSE_START = dt_time(14, 47)
_T2_PRECLOSE_END = dt_time(14, 50)
#: 盘后补全窗口（含两端）：15:00–15:10 分批补当日，只补不拉盘中增量。
_POST_CLOSE_FILL_START = dt_time(15, 0)
_POST_CLOSE_FILL_END = dt_time(15, 10)
#: 单票盘后补全的最大尝试轮数（用尽后交给缺口台账 + 次日回补）。
_POST_CLOSE_MAX_ATTEMPTS = 2
#: 默认拉取窗口：收盘后仍多留 5 分钟，保证「收盘后那一轮」能落在 15:00 之后。
DEFAULT_WINDOW_START = "09:15"
DEFAULT_WINDOW_END = "15:05"
#: 盘前历史回填窗口起点（2026-11-26）：只做当日首轮回填（补昨日及更早缺口），
#: 让「昨日分钟缺失」在集合竞价前补齐；该窗口内不做 intraday 轮询（无新数据，
#: 只会空转请求）。回填完成后空闲到 09:15，与原先 intraday 口径完全一致。
#: 取 09:05 而非更早：昨日数据收盘后即定型，08:45 与 09:05 拉到的内容相同；
#: 09:05 既能避开过早全量探活把故障站打进隔离期，又给 09:31 兜底留足余量。
DEFAULT_PRE_OPEN_BACKFILL_START = "09:05"
#: 每轮最多复测的主站数（避免少数死站拖慢盘中轮次）。
_PROBE_BATCH_PER_ROUND = 2
#: 标签级回补时单票最多向前翻页数（800 根/页 ≈ 3.3 个交易日/页）。
_MAX_REPAIR_PAGES = 8
#: 缺口/回补事件统一 gate 名（判决库/前端按此聚合「分钟数据」类告警）。
GATE = "minute_data"
#: 当日缺口补齐时在「已闭合应得根数」之外多取的根数：源侧最新一根可能正在
#: 形成（标签晚于当前分钟），多取几根才能保证请求区间覆盖到 09:31。
_TODAY_FILL_MARGIN = 5


class DownloadError(Exception):
    """单只标的本轮下载失败（进入下一轮重试）。"""


class DownloadCancelled(Exception):
    """线程收到停止信号。"""


@dataclass
class DownloadConfig:
    lookback_trading_days: int = DEFAULT_LOOKBACK_TRADING_DAYS
    period: str = PERIOD
    interval_seconds: float = 60.0
    page_size: int = MAX_PAGE
    #: 盘中轮次每票只取最新 N 根（0 = 关闭，退回整页 800 根）。历史缺口交给
    #: 每个交易日首轮的 lookback 回填；盘中反复拉整页只会把已覆盖的历史重写
    #: 一遍（实测 800 根/票 ×251 票 = 20 万行/轮）。
    intraday_count: int = 10
    #: 全局请求速率（不是每连接），所有连接共用同一个限频器。
    #: ``None`` = 按池规模自适应；显式值 = 人工覆盖（0 仍表示不限频）。
    max_req_per_second: Optional[float] = None
    #: 并发连接数；`None` = 按池规模自适应；1 = 单线程顺序。
    connections: Optional[int] = None
    #: 按池规模自适应开关；关闭时退回「显式值或保守默认 4/12」。
    adaptive_enabled: bool = True
    #: 自适应上下限夹取（防止映射把连接/限频推出可接受范围）。
    connections_max: int = 12
    max_req_per_second_max: float = 36.0
    #: 利用率观测与自动抬档：连续 N 轮顶格/超时 → 告警一次并抬一档。
    high_streak_threshold: int = 3
    high_watermark: float = 0.9
    max_raise_tiers: int = 1
    #: 利用率告警冷却（秒）：同一原因在窗口内只报一次，避免每 3 轮刷屏
    #: （2026-11-30 实测一天 38 条，全是「限频器吃满」这种常态）。
    alert_cooldown_seconds: float = 600.0
    #: 连续多少轮「无压力」才回落一档：档位不能只升不降（长期低负载降档）。
    relax_streak_threshold: int = 6
    retry_times: int = 2
    retry_backoff_seconds: float = 1.5
    request_timeout_seconds: float = 5.0
    failure_threshold: int = 3
    isolation_seconds: float = 60.0
    #: 每个交易日的拉取窗口（含两端，``HH:MM``）。窗口外不请求、不写库。
    window_start: str = DEFAULT_WINDOW_START
    window_end: str = DEFAULT_WINDOW_END
    #: 盘前历史回填窗口起点（``HH:MM``）：该时刻到 ``window_start`` 之间只跑
    #: 「当日首轮回填」（补昨日及更早缺口），不做 intraday 轮询；空串/None 关闭。
    pre_open_backfill_start: str = DEFAULT_PRE_OPEN_BACKFILL_START
    #: 分层取数总开关（默认关）：关闭时**只记录**档位观测，请求量/周期一律不变；
    #: 打开后才按档位筛选本轮标的（t0 每轮、t1 每 300 秒、t2 只在 14:47 一根）。
    tiering_enabled: bool = False
    #: 盘后补全开关（默认关，独立于 tiering）：15:00–15:10 全池分批补当日。
    post_close_fill_enabled: bool = False
    #: 盘后补全每轮最多派发的票数（2000 只约 5 轮跑完）。
    post_close_fill_batch: int = 400
    #: 缺根台账扫描时点（``HH:MM``，空串 = 默认：15:05，盘后补全开启时
    #: 后移到补全结束 +1 分钟，避免把「还没补」记成真缺口）。
    gap_scan_time: str = ""

    @classmethod
    def from_section(cls, section: Optional[dict]) -> "DownloadConfig":
        section = section if isinstance(section, dict) else {}
        tiering = _bool(section.get("tiering_enabled"), False)
        return cls(
            lookback_trading_days=_int(
                section.get("lookback_trading_days"),
                DEFAULT_LOOKBACK_TRADING_DAYS),
            period=str(section.get("period") or PERIOD),
            interval_seconds=_float(section.get("interval_seconds"), 60.0),
            page_size=min(max(_int(section.get("page_size"), MAX_PAGE), 1),
                          MAX_PAGE),
            intraday_count=min(
                max(_int(section.get("intraday_count"), 10), 0), MAX_PAGE),
            max_req_per_second=_optional_float(
                section.get("max_req_per_second")),
            connections=_clamp_connections(section.get("connections")),
            adaptive_enabled=_bool(section.get("adaptive_enabled"), True),
            connections_max=min(max(
                _int(section.get("connections_max"), 12), 1), 16),
            max_req_per_second_max=_float(
                section.get("max_req_per_second_max"), 36.0),
            high_streak_threshold=max(
                _int(section.get("high_streak_threshold"), 3), 1),
            high_watermark=_ratio(section.get("high_watermark"), 0.9),
            max_raise_tiers=max(_int(section.get("max_raise_tiers"), 1), 0),
            alert_cooldown_seconds=_float0(
                section.get("alert_cooldown_seconds"), 600.0),
            relax_streak_threshold=max(
                _int(section.get("relax_streak_threshold"), 6), 1),
            retry_times=max(_int(section.get("retry_times"), 2), 0),
            # 0 = 不等待退避 / 不隔离，均为合法语义（见 _wait 与 HostPool），
            # 用 _float0 保留；缺省/None/空串才回落默认。
            retry_backoff_seconds=_float0(
                section.get("retry_backoff_seconds"), 1.5),
            request_timeout_seconds=_float(
                section.get("request_timeout_seconds"), 5.0),
            failure_threshold=max(_int(section.get("failure_threshold"), 3), 1),
            # HostPool 对 isolation_seconds 做 max(..., 0.0)，0 = 不隔离是合法值。
            isolation_seconds=_float0(
                section.get("isolation_seconds"), 60.0),
            window_start=str(
                section.get("window_start") or DEFAULT_WINDOW_START),
            window_end=str(section.get("window_end") or DEFAULT_WINDOW_END),
            pre_open_backfill_start=str(
                section.get("pre_open_backfill_start")
                if section.get("pre_open_backfill_start") is not None
                else DEFAULT_PRE_OPEN_BACKFILL_START),
            tiering_enabled=tiering,
            post_close_fill_enabled=_bool(
                section.get("post_close_fill_enabled"), False),
            post_close_fill_batch=min(max(
                _int(section.get("post_close_fill_batch"), 400), 1), 5000),
            gap_scan_time=str(section.get("gap_scan_time") or ""),
        )


#: 池规模 → (connections, rps) 确定性映射。每档按「单连接约 3 req/s」的实测
#: 吞吐外推；``single_host_sustainable`` 指 60s 轮询间隔内能否跑完全池。
SIZING_TIERS: Tuple[dict, ...] = (
    {"max_pool": 150, "label": "≤150", "connections": 2,
     "max_req_per_second": 6.0, "single_host_sustainable": True,
     "note": "小池不浪费连接"},
    {"max_pool": 400, "label": "151–400", "connections": 4,
     "max_req_per_second": 12.0, "single_host_sustainable": True,
     "note": "251 只实测档（11.95 req/s 顶格）"},
    {"max_pool": 800, "label": "401–800", "connections": 6,
     "max_req_per_second": 18.0, "single_host_sustainable": True,
     "note": "621 只约 35s/轮，余量 <20s"},
    {"max_pool": 2000, "label": "801–2000", "connections": 8,
     "max_req_per_second": 24.0, "single_host_sustainable": False,
     "note": "2000 只约 83s/轮，单主站 60s 不可持续；建议 interval≥120s 或 2 主站分片"},
    {"max_pool": 6000, "label": "2001–6000", "connections": 10,
     "max_req_per_second": 30.0, "single_host_sustainable": False,
     "note": "5581 只约 186s/轮，必须多主站分片（≥3–4）"},
    {"max_pool": None, "label": ">6000", "connections": 12,
     "max_req_per_second": 36.0, "single_host_sustainable": False,
     "note": "已达连接/限频上限，需分片+扩间隔"},
)


def _tier_for_pool(pool_size: int) -> int:
    size = max(int(pool_size or 0), 0)
    for idx, tier in enumerate(SIZING_TIERS):
        limit = tier["max_pool"]
        if limit is None or size <= limit:
            return idx
    return len(SIZING_TIERS) - 1


def sizing_for_pool(pool_size: int, *, connections_max: int = 12,
                    max_req_per_second_max: float = 36.0,
                    tier_bonus: int = 0) -> dict:
    """确定性「池规模 → connections / rps」映射（含上下限夹取）。"""
    base_idx = _tier_for_pool(pool_size)
    bonus = max(int(tier_bonus or 0), 0)
    idx = min(base_idx + bonus, len(SIZING_TIERS) - 1)
    tier = SIZING_TIERS[idx]
    conn = min(max(int(tier["connections"]), 1),
               max(int(connections_max), 1), 16)
    rps = min(max(float(tier["max_req_per_second"]), 1.0),
              max(float(max_req_per_second_max), 1.0))
    return {
        "tier_index": idx,
        "base_tier_index": base_idx,
        "tier": tier["label"],
        "connections": conn,
        "max_req_per_second": rps,
        "single_host_sustainable": bool(tier["single_host_sustainable"]),
        "note": tier["note"],
    }


def sizing_table(*, connections_max: int = 12,
                 max_req_per_second_max: float = 36.0) -> List[dict]:
    """完整建议配置表（供前端按池规模对照）。"""
    out: List[dict] = []
    for idx, tier in enumerate(SIZING_TIERS):
        out.append({
            "tier_index": idx,
            "tier": tier["label"],
            "max_pool": tier["max_pool"],
            "connections": min(max(int(tier["connections"]), 1),
                               max(int(connections_max), 1), 16),
            "max_req_per_second": min(
                max(float(tier["max_req_per_second"]), 1.0),
                max(float(max_req_per_second_max), 1.0)),
            "single_host_sustainable": bool(tier["single_host_sustainable"]),
            "note": tier["note"],
        })
    return out


class RateLimiter:
    """最简令牌间隔限频：保证相邻请求间隔 >= 1/qps。"""

    def __init__(self, qps: float, clock=time.monotonic,
                 sleep: Optional[Callable[[float], None]] = time.sleep) -> None:
        self.qps = float(qps or 0)
        self._clock = clock
        self._sleep = sleep
        self._interval = 1.0 / self.qps if self.qps > 0 else 0.0
        self._next = 0.0
        self._lock = threading.Lock()

    def acquire(self) -> None:
        if self._interval <= 0:
            return
        with self._lock:
            now = self._clock()
            wait = self._next - now
            if wait > 0 and self._sleep is not None:
                self._sleep(wait)
                now += wait
            self._next = max(now, self._next) + self._interval


def planned_missing_days(code: str, start: date, end: date, *,
                         db_path=None) -> List[date]:
    """按台账覆盖段计算缺日（不依赖文件指纹）。

    ``plan_from_ledger`` 在无指纹时会把记录判为不可信且不给缺日；这里直接
    读它的 ``ranges`` / ``empty_days`` 结果，配合 ``trading_days`` 求差集。
    """
    if end < start:
        return []
    plan = ledger.plan_from_ledger(
        code, PERIOD, start, end, source=SOURCE, field=ledger.FIELD_ALL,
        db_path=db_path)
    known = set()
    expected = ledger.trading_days(start, end)
    # plan_from_ledger 返回的 ranges 是 ISO 字符串对，需要转回 date 再比较。
    ranges: List[Tuple[date, date]] = []
    for item in plan.get("ranges") or []:
        try:
            a, b = item
            ranges.append((date.fromisoformat(str(a)[:10]),
                           date.fromisoformat(str(b)[:10])))
        except (TypeError, ValueError):
            continue
    for d in expected:
        if any(a <= d <= b for a, b in ranges):
            known.add(d)
    for text in plan.get("empty_days") or []:
        try:
            known.add(date.fromisoformat(str(text)[:10]))
        except ValueError:
            continue
    return [d for d in expected if d not in known]


def expected_today_labels(today: date, now: datetime) -> List[datetime]:
    """当日「开盘后已闭合」应得的 1m 标签（09:31 起，含午休/收盘边界）。

    口径与 ``planned_missing_labels(up_to=_minute_floor(now))`` 一致：只用严格
    早于当前分钟桶的标签（正在形成的那根不算已闭合）。午休（11:31–13:00）
    与收盘（15:00 之后）由 :func:`labels_between` 的时段过滤天然排除。
    """
    if today != now.date():
        return []
    return labels_between(
        datetime.combine(today, dt_time(9, 30)), _minute_floor(now))


class MinuteDownloadService:
    """盘中循环下载器（daemon 线程，可停止）。"""

    def __init__(
        self,
        store: MinuteStore,
        config: Optional[DownloadConfig] = None,
        host_pool: Optional[HostPool] = None,
        codes_provider: Optional[Callable[[], Iterable[str]]] = None,
        ledger_db_path=None,
        request_fn: Optional[Callable] = None,
        clock: Optional[Callable[[], datetime]] = None,
        on_event: Optional[Callable[[dict], None]] = None,
        probe_fn: Optional[Callable[[str, int], float]] = None,
    ) -> None:
        self.store = store
        self.config = config or DownloadConfig()
        self.host_pool = host_pool or load_host_pool(
            failure_threshold=self.config.failure_threshold,
            isolation_seconds=self.config.isolation_seconds)
        self.codes_provider = codes_provider
        self.ledger_db_path = ledger_db_path
        self._request = request_fn
        self._probe = probe_fn
        self._clock = clock
        self._on_event = on_event
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._round_lock = threading.Lock()
        # 自适应生效值（初始保守 4/12；首个 active 轮按池规模重算）。
        self._effective_connections = min(
            max(_int(self.config.connections, 4), 1), 16)
        initial_rps = self.config.max_req_per_second
        self._effective_rps = float(initial_rps) if initial_rps is not None \
            else 12.0
        self._raise_bonus = 0
        self._limiter = RateLimiter(self._effective_rps)
        # 客户端按「工作线程 × 主站」缓存：同一 socket 绝不被两个线程同时使用。
        self._clients: Dict[Tuple[int, str, int], object] = {}
        self._clients_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._pool: Optional[ThreadPoolExecutor] = None
        self._pool_size = 0
        self._codes: List[str] = []
        # 分层档位（只观测）：随 ``_codes`` 同轮刷新，缺省/未知一律 t0。
        self._tiers: Dict[str, str] = {}
        self._tier_stats: dict = {}
        # 分层派发节拍（tiering 开启才用）：t1 上次派发时刻、t2 当日是否已预拉。
        self._last_lowfreq_at: Optional[datetime] = None
        self._preclose_day: Optional[date] = None
        # 盘后补全（15:00–15:10 全池分批补当日）：待补队列 / 已完成 / 尝试次数。
        #   claim 与盘中补齐（``_today_fill_codes``）**分开**：t2 在 14:47 走过
        #   盘中路径时不能把 15:00 的补全「claim 掉」。
        self._post_close_lock = threading.Lock()
        self._post_close_day: Optional[date] = None
        self._post_close_pending: Deque[str] = deque()
        self._post_close_done: Set[str] = set()
        self._post_close_attempts: Dict[str, int] = {}
        self._post_close_fill_codes: Set[str] = set()
        self._post_close_stats: dict = {
            "attempted": 0, "filled": 0, "failed": 0,
            "last_at": None, "sample_failed": [], "pending": 0,
        }
        self._last_empty_warn = 0.0
        self._last_unavailable_warn = 0.0
        self._last_tiers_warn = 0.0
        self._stats = {"requests": 0, "failed_requests": 0, "bars_written": 0}
        self._rounds = 0
        # 当日是否已跑过「历史缺口回填」轮（每日首轮做一次，其余轮只取最新 N 根）。
        self._backfill_day: Optional[date] = None
        # 当日缺口补齐（每票每日一次）：会话中途启动时今日早段从未入库，
        # 而盘中轮只取最新 intraday_count 根，不自愈（2026-12-25 实测 11:12
        # 启动的 103 只只有 11:08 之后的 23 根）。补齐只能做一次，避免每轮都拉。
        self._today_fill_lock = threading.Lock()
        self._today_fill_day: Optional[date] = None
        self._today_fill_codes: Set[str] = set()
        # 当日 1m 缺根台账是否已扫描（收盘后一次）。
        self._gap_scan_day: Optional[date] = None
        # 标签级回补（P0-a）：待处理队列 + 台账驱动的计划 + 观测计数。
        #   ``_pending_repairs`` 由缺根扫描产出（含盘中停会话前补扫的结果）；
        #   ``_gap_repair_plan`` 由台账里近 lookback 的缺口行生成（票 → 日期）；
        # 两者都只决定「值得去补」的 (票, 日)，真实缺失标签一律按库内数据重算。
        self._repair_lock = threading.Lock()
        self._pending_repairs: Set[Tuple[str, date]] = set()
        self._gap_repair_plan: Dict[str, List[date]] = {}
        self._gap_plan_day: Optional[date] = None
        self._repair_stats: dict = {
            "attempted": 0, "repaired": 0, "failed": 0,
            "last_at": None, "last_error": "", "last_labels": 0,
        }
        # 当日是否已做过「全量站点探活」（每日首个 active 轮一次）。
        self._probe_day: Optional[date] = None
        self._last_round_at: Optional[str] = None
        self._last_summary: dict = {}
        self._last_error = ""
        # 利用率观测（每轮 actual_rps/上限、轮次耗时/interval）与自动抬档状态。
        self._util_lock = threading.Lock()
        self._util: dict = {
            "actual_rps": None,
            "rps_cap": self._effective_rps,
            "rps_ratio": None,
            "round_seconds": None,
            "interval_seconds": float(self.config.interval_seconds or 0),
            "elapsed_ratio": None,
            "high_streak": 0,
            "low_streak": 0,
            "saturated": False,
            "rps_saturated": False,
            "alerts": 0,
            "last_alert_at": None,
            "last_alert_reason": "",
            "last_relax_at": None,
            "raise_exhausted": False,
            "last_round_at": None,
        }
        # 线程监督（会话 tick 据此判断是否需要重建）：启动时刻、异常退出原因。
        self._started_at: Optional[datetime] = None
        self._thread_error = ""
        # 交易时段门控：窗口含两端；state 为 None 时首轮评估必打一行日志。
        self._window_start = _parse_hhmm(
            self.config.window_start, dt_time(9, 15))
        self._window_end = _parse_hhmm(
            self.config.window_end, dt_time(15, 5))
        #: 盘前回填窗口起点；``None`` = 关闭（回到「09:15 才首轮回填」旧行为）。
        _pre_open_raw = str(
            getattr(self.config, "pre_open_backfill_start", "") or "").strip()
        self._pre_open_backfill_start: Optional[dt_time] = (
            _parse_hhmm(_pre_open_raw, dt_time(9, 5))
            if _pre_open_raw else None)
        if (self._pre_open_backfill_start is not None
                and self._pre_open_backfill_start >= self._window_start):
            logger.warning(
                "分钟下载器盘前回填起点 %s 不早于拉取窗口起点 %s，已忽略",
                self._pre_open_backfill_start.strftime("%H:%M"),
                self._window_start.strftime("%H:%M"))
            self._pre_open_backfill_start = None
        #: 缺根台账扫描时点：显式配置优先；否则 15:05，盘后补全开启时后移到
        #: 补全结束 +1 分钟（否则会把「还没补」记成真缺口，见 0025 方案 §3.3）。
        _gap_scan_raw = str(
            getattr(self.config, "gap_scan_time", "") or "").strip()
        if _gap_scan_raw:
            self._gap_scan_time = _parse_hhmm(_gap_scan_raw, _GAP_SCAN_TIME)
        else:
            self._gap_scan_time = _GAP_SCAN_TIME
            if self.config.post_close_fill_enabled:
                after_fill = _shift_hhmm(_POST_CLOSE_FILL_END, 1)
                if after_fill > self._gap_scan_time:
                    self._gap_scan_time = after_fill
        self._last_gate_state: Optional[str] = None
        # 交易日历可用性："calendar" / "fallback"（仅状态切换时记日志）。
        self._calendar_mode: Optional[str] = None
        if self._window_end < _CLOSE_TIME:
            logger.warning(
                "分钟下载窗口结束 %s 早于收盘登记时刻 %s：当日覆盖要等到"
                "次日才会登记（默认 %s 即为此保留）",
                self.config.window_end, _CLOSE_TIME,
                DEFAULT_WINDOW_END)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def pool_codes(self) -> List[str]:
        """下载池当前标的（6 位代码）；供覆盖缺口比对，只读快照。"""
        return list(self._codes)

    def start(self) -> bool:
        if self.running:
            return False
        try:
            self.store.ensure_schema()
        except Exception:
            logger.exception("分钟存储初始化失败，下载器不启动")
            return False
        self._stop.clear()
        self._thread_error = ""
        self._started_at = self._now()
        self._thread = threading.Thread(
            target=self._loop, name="minute-download", daemon=True)
        self._thread.start()
        logger.info(
            "分钟下载器已启动：lookback=%d 交易日 interval=%.0fs qps=%.1f "
            "connections=%d 自适应=%s 窗口=%s-%s 盘前回填=%s 分层=%s "
            "盘后补全=%s 缺口扫描=%s",
            self.config.lookback_trading_days, self.config.interval_seconds,
            self._effective_rps, self._connections(),
            "on" if self.config.adaptive_enabled else "off",
            self._window_start.strftime("%H:%M"),
            self._window_end.strftime("%H:%M"),
            (self._pre_open_backfill_start.strftime("%H:%M")
             if self._pre_open_backfill_start else "off"),
            # 分层开关：关闭时请求量与周期逐字不变（只观测）。
            ("on（t1 每 %.0fs）" % float(T1_INTERVAL_SECONDS)
             if self.config.tiering_enabled else "off（仅观测）"),
            ("on（%s-%s 每轮 %d 只）" % (
                _POST_CLOSE_FILL_START.strftime("%H:%M"),
                _POST_CLOSE_FILL_END.strftime("%H:%M"),
                int(self.config.post_close_fill_batch))
             if self.config.post_close_fill_enabled else "off"),
            self._gap_scan_time.strftime("%H:%M"))
        return True

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=max(float(timeout), 0.0))
        # 停会话前补扫一次缺根台账（P0-a）：会话在收盘前停止时，主循环不会走到
        # 15:05 的收盘扫描，当日尾部缺口（实测 2026-12-11 停在 14:49）连台账都
        # 没有 → 事后既不可见也不可回补。强制扫描只落库、不联网。
        # 只在「真的作为常驻线程跑过（start）时」补扫：缠论扩面等一次性
        # ``run_once`` + ``stop`` 的用法不产生当日缺口行（否则盘中每次扩面都会
        # 把「当日未收盘」误记成影响判定的缺口）。
        if thread is not None:
            try:
                self._maybe_scan_label_gaps(self._now(), force=True)
            except Exception:  # noqa: BLE001 — 停止路径不得因台账失败而抛错
                logger.warning("停止前缺根台账扫描失败", exc_info=True)
        self._shutdown_pool()
        self._close_clients()
        self._thread = None
        logger.info("分钟下载器已停止")

    def _close_clients(self) -> None:
        with self._clients_lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            try:
                client.close()
            except Exception:  # pragma: no cover - 关闭失败不影响退出
                pass

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    def _loop(self) -> None:
        try:
            while not self._stop.is_set():
                if getattr(self, "batch_paused", False):
                    # 批量报单快速通道窗口：暂缓新一轮 7709 抓取，错开资源争抢；
                    # 线程保持存活，结束即恢复，不触发监督重建。
                    self._wait(0.5)
                    continue
                started = time.monotonic()
                try:
                    summary = self.run_once()
                except DownloadCancelled:
                    break
                except Exception:
                    logger.exception("分钟下载轮次异常（下一轮继续）")
                else:
                    elapsed = time.monotonic() - started
                    if summary.get("codes"):
                        # 每轮一行：用于人工核对「首轮回溯 → 次轮增量」是否按预期。
                        logger.info(
                            "分钟下载轮次 #%d：codes=%d requests=%d bars=%d "
                            "failures=%d empty_days=%d 用时=%.1fs",
                            self._rounds, summary["codes"], summary["requests"],
                            summary["bars"], summary["failures"],
                            summary["empty_days"], elapsed)
                elapsed = time.monotonic() - started
                self._wait(self.config.interval_seconds - elapsed)
        except BaseException as exc:  # noqa: BLE001 — 线程退出必须可观测
            self._thread_error = "%s: %s" % (type(exc).__name__, exc)
            logger.error(
                "分钟下载线程异常终止（会话监督将重建）：%s",
                self._thread_error, exc_info=True)
        finally:
            # 非 stop() 主动停止的退出，一律留一条 error，避免线程静默消失。
            if not self._stop.is_set() and not self._thread_error:
                self._thread_error = "thread exited without stop signal"
                logger.error("分钟下载线程意外退出（未收到停止信号）")

    def _wait(self, seconds: float) -> None:
        if seconds and seconds > 0:
            self._stop.wait(seconds)

    def run_once(self) -> dict:
        """执行一轮抓取（供循环与测试直接调用）。

        先过交易时段门控：窗口外/非交易日直接返回空轮（不取标的、不发请求、
        不写库），仅在状态切换时打一行日志。

        标的清单在本函数内去重（``_refresh_codes``），每只票只提交一次任务；
        单票的多页仍在该工作线程内顺序拉取，不会重复抓取或乱序覆盖。
        ``connections<=1`` 走单线程顺序路径，行为与旧实现逐字一致。

        分层（``tiering_enabled``）只筛选**本轮派发集合**：
        - 当日首轮（``backfill``）永远全池，不能被分档裁掉；
        - t0 每轮、t1 每 ``T1_INTERVAL_SECONDS``、t2 只在 ``[14:47,14:50)``；
        - ``_codes`` 始终是全池（台账/缺口扫描/自适应都用它）。
        """
        with self._round_lock:
            now = self._now()
            state = self._gate_state_at(now)
            self._note_gate(state)
            pullable = state in ("active", "pre_open_backfill", "post_close")
            if pullable:
                # 站点健康复测：隔离中/探活失败/长期未成功的站先探活，
                # 通过才回轮换池，避免真实请求反复撞死站或单站长期硬扛。
                # 当日首个 active 轮全量探活一次，避免开盘首轮把真实请求
                # 打到已知死站（之后每轮最多 2 个，不拖慢盘中轮次）。
                full_probe = self._probe_day != now.date()
                self._probe_hosts(full=full_probe)
                if full_probe:
                    self._probe_day = now.date()
            codes = self._refresh_codes() if pullable else []
            if state == "pre_open_backfill" and self._backfill_day == now.date():
                # 盘前回填已完成：不做 intraday 空转（开盘前无新 bar），
                # 安静等到 09:15 再进入常规轮询。
                codes = []
            mode = self._round_mode(now) if codes else "idle"
            if state == "post_close" and codes and mode != "backfill":
                # 收盘后没有新分钟：该窗口只跑补全，不再跑 intraday。
                mode = "post_close"
            summary = {
                "codes": len(codes), "bars": 0, "requests": 0,
                "failures": 0, "empty_days": 0, "mode": mode,
            }
            if codes:
                if mode == "backfill":
                    # 当日首轮回填：顺带把台账里「有真缺标签」的 (票, 日) 排进
                    # 计划——整天缺日由 planned_missing_days 负责，同日缺口只能
                    # 靠标签级回补闭环（12-11 14:50–15:00 那类永不回补的尾部）。
                    self._load_gap_repair_plan(now)
                due = self._round_due(codes, mode, now)
                summary["codes"] = len(due)
                elapsed = 0.0
                if due:
                    # 档位永远按**全池**算，不按本轮实际派发的子集：分层后
                    # t1/t2 轮的 due 集合会显著小于全池，用 len(due) 会把档位
                    # 算成小池（rps 降档 → t0 轮变慢），回落逻辑也依赖全池口径。
                    self._apply_adaptive(len(self._codes))
                    started = time.monotonic()
                    if self._connections() <= 1:
                        self._run_sequential(due, summary, mode)
                    else:
                        self._run_pool(due, summary, mode)
                    elapsed = time.monotonic() - started
                    self._observe_utilization(summary, elapsed, state)
                    if mode == "post_close":
                        # 三层记账之二：本书 + status().post_close。
                        summary["post_close"] = self._settle_post_close(
                            due, summary)
                    # 回填轮整轮失败（全票失败/零写入）→ 撤销当日「已回填」
                    # 标记，下一轮重试，避免开盘首轮断网导致全天没有历史补齐。
                    if mode == "backfill" and summary["bars"] == 0 \
                            and summary["failures"]:
                        self._backfill_day = None
                # 分层观测：各档代码数/必须 60 秒的比例/需求 rps vs 实际 rps。
                self._observe_tiers(summary, elapsed)
            # 收盘后一次：把当日 1m 标签缺口写入台账（源级可解释缺口）。
            # 用当前时刻而非轮次起点：盘后补全轮可能跨过扫描时点边界。
            self._maybe_scan_label_gaps(self._now())
            self._rounds += 1
            # 记「轮次结束」时刻：status 的 last_round_age_seconds 是「最近一轮
            # 多久前完成的」，用起点会把 45s 的健康轮报成 60–105s（2026-12-01）。
            self._last_round_at = self._now().strftime("%Y-%m-%d %H:%M:%S")
            self._last_summary = summary
            return summary

    # ------------------------------------------------------------------
    # 交易时段门控
    # ------------------------------------------------------------------

    def _round_mode(self, now: datetime) -> str:
        """当日首轮做一次历史缺口回填（backfill），其余轮只取最新 N 根（intraday）。

        盘中反复回填没有收益：``planned_missing_days`` 每票一次 SQLite 查询，整页
        800 根把最近三天已覆盖的行重写一遍（实测 20 万行/轮）。把「补历史」和
        「追当日」拆成两种轮次，盘中每票只写最新 ``intraday_count`` 根。
        """
        if not self.config.intraday_count:
            return "backfill"
        if self._backfill_day != now.date():
            self._backfill_day = now.date()
            return "backfill"
        return "intraday"

    def _gate_state_at(self, now: datetime) -> str:
        """返回当前的拉取状态（窗口含两端：09:15 与 15:05 都算窗口内）。

        2026-11-26 新增 ``pre_open_backfill``：盘前回填窗口 [start, 09:15) 只允许
        执行「当日首轮回填」（补昨日及更早的历史缺口），让缺失分钟在集合竞价前
        补齐；该窗口内不做 intraday 轮询，回填完成后空闲等待 09:15。

        ``post_close``（``post_close_fill_enabled`` 开启时）：[15:00, 15:10] 只跑
        盘后补全。优先级高于 ``after_window``，因此即使 ``window_end=15:05`` 也能
        在 15:05–15:10 继续补当日。
        """
        if not self._is_trading_day(now.date()):
            return "non_trading_day"
        t = now.time()
        if (self.config.post_close_fill_enabled
                and _POST_CLOSE_FILL_START <= t <= _POST_CLOSE_FILL_END):
            return "post_close"
        if (self._pre_open_backfill_start is not None
                and self._pre_open_backfill_start <= t < self._window_start):
            return "pre_open_backfill"
        if t < self._window_start:
            return "before_window"
        if t > self._window_end:
            return "after_window"
        return "active"

    # ------------------------------------------------------------------
    # 分层派发（tiering 关闭时逐字等于全池）
    # ------------------------------------------------------------------

    def _round_due(self, codes: Sequence[str], mode: str,
                   now: datetime) -> List[str]:
        """本轮要请求的代码集合（分层开关关闭 = 全池，与接入前逐字一致）。"""
        if mode == "post_close":
            return self._post_close_pending_slice(now)
        if not self.config.tiering_enabled:
            return list(codes)
        if mode == "backfill":
            # 首轮必须全池回填：分层不得裁掉 t1/t2 的当日早段（0025 §3.1）。
            # 同时把 t1 节拍起点设在首轮，避免「首轮刚拉完、次轮又拉 t1」。
            self._last_lowfreq_at = now
            return list(codes)
        due = [code for code in codes if self._tier_of(code) == TIER_T0]
        if self._lowfreq_due(now):
            due.extend(code for code in codes
                       if self._tier_of(code) == TIER_T1)
        due.extend(self._preclose_due(codes, now))
        return due

    def _lowfreq_due(self, now: datetime) -> bool:
        """t1 是否到了派发节拍（距上次 ≥ ``t1_interval - interval/2``）。

        首次返回 ``True``；不用 ``minute % 5 == 0`` 判定——轮次被拉长会漏拍。
        """
        interval = float(self.config.interval_seconds or 0)
        last = self._last_lowfreq_at
        if last is None:
            self._last_lowfreq_at = now
            return True
        gap = max(float(T1_INTERVAL_SECONDS) - interval / 2.0, 0.0)
        if (now - last).total_seconds() >= gap:
            self._last_lowfreq_at = now
            return True
        return False

    def _preclose_due(self, codes: Sequence[str],
                      now: datetime) -> List[str]:
        """t2 的盘前预拉：``[14:47,14:50)`` 内每票一根，当日一次。"""
        if not self.config.tiering_enabled:
            return []
        t = now.time()
        if t < _T2_PRECLOSE_START or t >= _T2_PRECLOSE_END:
            return []
        if self._preclose_day == now.date():
            return []
        self._preclose_day = now.date()
        return [code for code in codes if self._tier_of(code) == TIER_T2]

    # ------------------------------------------------------------------
    # 盘后补全（15:00–15:10 全池分批补当日）
    # ------------------------------------------------------------------

    def _post_close_pending_slice(self, now: datetime) -> List[str]:
        """取本轮补全批次（全池装 deque，每轮最多 ``post_close_fill_batch``）。"""
        today = now.date()
        batch = max(int(self.config.post_close_fill_batch or 0), 1)
        with self._post_close_lock:
            if self._post_close_day != today:
                self._post_close_day = today
                self._post_close_pending = deque(self._codes)
                self._post_close_done = set()
                self._post_close_attempts = {}
                self._post_close_fill_codes = set()
                self._post_close_stats = {
                    "attempted": 0, "filled": 0, "failed": 0,
                    "last_at": None, "sample_failed": [],
                    "pending": len(self._post_close_pending),
                }
            out: List[str] = []
            while self._post_close_pending and len(out) < batch:
                code = self._post_close_pending.popleft()
                if code in self._post_close_done:
                    continue
                out.append(code)
            return out

    def _settle_post_close(self, attempted: Sequence[str],
                           summary: dict) -> dict:
        """一轮补全后的记账：成功入 done，失败按尝试次数回队/放弃。

        单票异常已由 ``_note_failure`` 记入 ``summary["failures"]`` 与
        ``_last_error``（第一层）；这里累计 ``_post_close_stats``（第二层）；
        尝试次数用尽仍失败的票留给 ``gap_scan_time`` 的缺口台账 + 次日回补
        （第三层）。
        """
        failed: Set[str] = set()
        for raw in summary.get("failed_codes") or ():
            try:
                _market, code6 = normalize_code(raw)
            except ValueError:
                continue
            failed.add(code6)
        attempted6: List[str] = []
        for raw in attempted:
            try:
                _market, code6 = normalize_code(raw)
            except ValueError:
                continue
            if code6 in attempted6:
                continue
            attempted6.append(code6)
        failed &= set(attempted6)
        with self._post_close_lock:
            for code6 in attempted6:
                if code6 in failed:
                    tries = int(self._post_close_attempts.get(code6) or 0) + 1
                    self._post_close_attempts[code6] = tries
                    if tries < _POST_CLOSE_MAX_ATTEMPTS:
                        self._post_close_pending.append(code6)
                else:
                    self._post_close_done.add(code6)
            stats = self._post_close_stats
            stats["attempted"] = int(stats.get("attempted") or 0) \
                + len(attempted6)
            stats["failed"] = int(stats.get("failed") or 0) + len(failed)
            stats["filled"] = int(stats.get("filled") or 0) \
                + (len(attempted6) - len(failed))
            stats["pending"] = len(self._post_close_pending)
            stats["last_at"] = self._now().strftime("%Y-%m-%d %H:%M:%S")
            if failed:
                stats["sample_failed"] = sorted(failed)[:5]
            snapshot = dict(stats)
        if failed:
            logger.warning(
                "盘后补全本轮失败 %d/%d 只（剩余待补 %d，示例 %s）",
                len(failed), len(attempted6), snapshot["pending"],
                snapshot["sample_failed"])
        return snapshot

    def _is_trading_day(self, day: date) -> bool:
        """交易日判定：周末硬规则 + 项目内置休市表；拿不到日历退化为工作日。

        口径与 ``kline_coverage_ledger.trading_days`` 一致（同一份
        ``BUILTIN_CLOSURES``）。该表只收录已核对年份，未收录年份或导入失败时
        按工作日放行，并只在「日历 ↔ 退化」切换时记一行日志，避免每分钟刷屏。
        """
        if day.weekday() >= 5:
            return False
        try:
            from core.engine.live.calendar import BUILTIN_CLOSURES
        except Exception as exc:  # pragma: no cover - 日历模块异常环境
            self._note_calendar_mode("fallback", "导入失败：%s" % exc)
            return True
        closed = BUILTIN_CLOSURES.get(day.year)
        if closed is None:
            self._note_calendar_mode(
                "fallback", "%d 年无内置休市表" % day.year)
            return True
        self._note_calendar_mode("calendar", "")
        return day not in closed

    def _note_calendar_mode(self, mode: str, detail: str) -> None:
        if mode == self._calendar_mode:
            return
        if mode == "fallback":
            logger.warning(
                "分钟下载器交易日历不可用（%s），退化为工作日判定", detail)
        elif self._calendar_mode == "fallback":
            logger.info("分钟下载器交易日历已恢复，按休市表判定")
        self._calendar_mode = mode

    def _note_gate(self, state: str) -> None:
        """只在进入/离开窗口时各打一行 info，窗口内不重复。"""
        if state == self._last_gate_state:
            return
        self._last_gate_state = state
        window = "%s-%s" % (self._window_start.strftime("%H:%M"),
                            self._window_end.strftime("%H:%M"))
        if state == "active":
            logger.info("分钟下载器已进入交易时段（%s），开始拉取", window)
        elif state == "pre_open_backfill":
            logger.info(
                "分钟下载器已进入盘前回填窗口（%s-%s），先补历史缺口，"
                "完成后空闲等待 09:15",
                (self._pre_open_backfill_start.strftime("%H:%M")
                 if self._pre_open_backfill_start else window),
                self._window_start.strftime("%H:%M"))
        elif state == "post_close":
            logger.info(
                "分钟下载器已进入盘后补全窗口（%s-%s），只补当日、"
                "不再拉盘中增量；缺口扫描在 %s",
                _POST_CLOSE_FILL_START.strftime("%H:%M"),
                _POST_CLOSE_FILL_END.strftime("%H:%M"),
                self._gap_scan_time.strftime("%H:%M"))
        elif state == "before_window":
            logger.info("分钟下载器已就绪，等待开盘窗口（%s）", window)
        elif state == "after_window":
            logger.info("分钟下载器已离开交易时段（%s），暂停拉取", window)
        else:
            logger.info("分钟下载器今日非交易日，暂停拉取")

    def _run_sequential(self, codes: Sequence[str], summary: dict,
                        mode: str = "backfill") -> None:
        for code in codes:
            if self._stop.is_set():
                break
            try:
                result = self._download_code(code, mode)
            except DownloadCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - 单票失败不拖垮整轮
                self._note_failure(code, exc, summary)
                continue
            self._merge_result(result, summary)

    def _run_pool(self, codes: Sequence[str], summary: dict,
                  mode: str = "backfill") -> None:
        """连接池路径：每只票一个任务，工作线程各自持有独立连接。"""
        pool = self._ensure_pool()
        futures = {pool.submit(self._download_code, code, mode): code
                   for code in codes}
        cancelled = self._stop.is_set()
        for fut in as_completed(futures):
            code = futures[fut]
            if self._stop.is_set() and not cancelled:
                cancelled = True
                for pending in futures:
                    pending.cancel()
            try:
                result = fut.result()
            except DownloadCancelled:
                cancelled = True
                continue
            except Exception as exc:  # noqa: BLE001 - 单票失败不拖垮整轮
                self._note_failure(code, exc, summary)
                continue
            self._merge_result(result, summary)
        if cancelled or self._stop.is_set():
            raise DownloadCancelled()

    def _merge_result(self, result: dict, summary: dict) -> None:
        summary["bars"] += result["bars"]
        summary["requests"] += result["requests"]
        summary["empty_days"] += result["empty_days"]

    def _note_failure(self, code: str, exc: Exception, summary: dict) -> None:
        summary["failures"] += 1
        # 本轮失败代码：盘后补全据此决定「回队重试 / 放弃交给缺口台账」。
        summary.setdefault("failed_codes", []).append(str(code))
        self._set_last_error("%s: %s" % (code, exc))
        logger.warning("分钟下载失败 code=%s：%s", code, exc)

    def _set_last_error(self, text: str) -> None:
        with self._stats_lock:
            self._last_error = text

    def _connections(self) -> int:
        return min(max(_int(getattr(self, "_effective_connections", 1), 1), 1),
                   16)

    # ------------------------------------------------------------------
    # 自适应（池规模 → connections/rps）+ 利用率观测
    # ------------------------------------------------------------------

    def _apply_adaptive(self, pool_size: int) -> None:
        """按当前池规模重算生效连接/限频；仅在轮次边界调用（无 worker 在跑）。"""
        cfg = self.config
        explicit_conn = cfg.connections is not None
        explicit_rps = cfg.max_req_per_second is not None
        if cfg.adaptive_enabled:
            sizing = sizing_for_pool(
                pool_size,
                connections_max=cfg.connections_max,
                max_req_per_second_max=cfg.max_req_per_second_max,
                tier_bonus=self._raise_bonus)
            conn = sizing["connections"]
            rps = sizing["max_req_per_second"]
        else:
            conn = _int(cfg.connections, 4)
            rps = float(cfg.max_req_per_second) \
                if cfg.max_req_per_second is not None else 12.0
        if explicit_conn:
            conn = int(cfg.connections)
        if explicit_rps:
            rps = float(cfg.max_req_per_second)
        conn = min(max(int(conn), 1), max(int(cfg.connections_max), 1), 16)
        rps_cap = max(float(cfg.max_req_per_second_max), 1.0)
        rps = 0.0 if rps == 0 else min(max(float(rps), 1.0), rps_cap)
        changed = (conn != self._effective_connections
                   or rps != self._effective_rps)
        self._effective_connections = conn
        self._effective_rps = rps
        if changed:
            self._limiter = RateLimiter(rps)
            logger.info(
                "分钟下载自适应：池=%d 生效 connections=%d rps=%.1f（档位 +%d）",
                pool_size, conn, rps, self._raise_bonus)

    def _observe_utilization(self, summary: dict, elapsed: float,
                             state: str) -> None:
        """记录本轮 actual_rps/上限、耗时/interval，并按轮次耗时判压力。

        压力只看 ``elapsed_ratio``（轮次耗时 / interval）：限频器吃满
        （actual_rps == 上限）是设计内的稳态——实测 rps 100% 时轮次只占
        interval 的 35%，不代表容量不足，因此 **rps 占比只展示、不触发
        告警与抬档**（2026-12-01 修正：旧口径一天刷 38 条相同告警并无必要
        地把 18→24）。

        - 连续 ``high_streak_threshold`` 轮有压力 → 告警（带冷却）并抬一档；
        - 连续 ``relax_streak_threshold`` 轮无压力且已抬过档 → 回落一档，
          避免档位只升不降（抬档后 ``raise_exhausted`` 也随之复位）。
        """
        if state != "active" or elapsed <= 0:
            return
        requests = int(summary.get("requests") or 0)
        actual_rps = requests / elapsed if requests > 0 else 0.0
        cap = float(self._effective_rps)
        rps_ratio = (actual_rps / cap) if cap > 0 else 0.0
        interval = float(self.config.interval_seconds or 0)
        elapsed_ratio = (elapsed / interval) if interval > 0 else 0.0
        watermark = float(self.config.high_watermark)
        pressure = elapsed_ratio >= watermark
        now = self._now()
        now_text = now.strftime("%Y-%m-%d %H:%M:%S")
        with self._util_lock:
            self._util.update({
                "actual_rps": round(actual_rps, 3),
                "rps_cap": cap,
                "rps_ratio": round(rps_ratio, 4),
                "round_seconds": round(elapsed, 3),
                "interval_seconds": interval,
                "elapsed_ratio": round(elapsed_ratio, 4),
                # saturated 的语义 = 轮次有压力（供前端红色高亮），
                # 限频器吃满单独用 rps_saturated 展示。
                "saturated": bool(pressure),
                "rps_saturated": bool(rps_ratio >= watermark),
                "last_round_at": now_text,
            })
            if not pressure:
                self._util["high_streak"] = 0
                self._util["low_streak"] = (
                    int(self._util.get("low_streak") or 0) + 1)
                low_streak = self._util["low_streak"]
            else:
                self._util["low_streak"] = 0
                low_streak = 0
                streak = int(self._util.get("high_streak") or 0) + 1
                self._util["high_streak"] = streak
        if not pressure:
            self._relax_tier_if_idle(now_text, low_streak, elapsed, interval,
                                     elapsed_ratio)
            return
        threshold = max(int(self.config.high_streak_threshold or 1), 1)
        if streak < threshold:
            return
        with self._util_lock:
            self._util["high_streak"] = 0
            if self._alert_in_cooldown(now):
                # 冷却期内只计数不告警：同一原因不重复刷屏。
                return
            self._util["alerts"] = int(self._util.get("alerts") or 0) + 1
            self._util["last_alert_at"] = now_text
            self._util["last_alert_reason"] = (
                "round_timeout" if elapsed_ratio >= 1.0 else "round_tight")
            alerts = self._util["alerts"]
            reason = self._util["last_alert_reason"]
        explicit = (self.config.connections is not None
                    or self.config.max_req_per_second is not None)
        can_raise = (self.config.adaptive_enabled and not explicit
                     and self._raise_bonus < int(self.config.max_raise_tiers))
        message = (
            "分钟下载利用率告警：轮次=%.1fs/%.0fs(%.0f%%) 连续%d轮接近/超过"
            "间隔；actual_rps=%.2f/%.1f(%.0f%%，仅展示)；%s"
            % (elapsed, interval, elapsed_ratio * 100, threshold,
               actual_rps, cap, rps_ratio * 100,
               ("自动抬一档" if can_raise else "已达上限，仅告警")))
        logger.warning("%s", message)
        self._emit_event({
            "gate": GATE,
            "rule": "adaptive_utilization",
            "message": message,
            "reason": reason,
            "actual_rps": round(actual_rps, 3),
            "rps_cap": cap,
            "rps_ratio": round(rps_ratio, 4),
            "round_seconds": round(elapsed, 3),
            "interval_seconds": interval,
            "elapsed_ratio": round(elapsed_ratio, 4),
            "alerts": alerts,
            "at": now_text,
        })
        if can_raise:
            self._raise_bonus += 1
            # 轮次已结束，安全地换到下一档（下一个 active 轮生效）。
            self._apply_adaptive(len(self._codes))
        else:
            with self._util_lock:
                self._util["raise_exhausted"] = True

    def _alert_in_cooldown(self, now: datetime) -> bool:
        """距上次利用率告警是否仍在冷却窗口内（0 = 不冷却）。"""
        seconds = float(self.config.alert_cooldown_seconds or 0)
        if seconds <= 0:
            return False
        last_text = self._util.get("last_alert_at")
        if not last_text:
            return False
        try:
            last = datetime.strptime(str(last_text), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return False
        return (now - last).total_seconds() < seconds

    def _relax_tier_if_idle(self, now_text: str, low_streak: int,
                            elapsed: float, interval: float,
                            elapsed_ratio: float) -> None:
        """长期无压力且此前抬过档 → 回落一档（档位不单向爬升）。"""
        threshold = max(int(self.config.relax_streak_threshold or 1), 1)
        if self._raise_bonus <= 0 or low_streak < threshold:
            return
        with self._util_lock:
            self._util["low_streak"] = 0
            self._util["last_relax_at"] = now_text
            self._util["raise_exhausted"] = False
        self._raise_bonus -= 1
        self._apply_adaptive(len(self._codes))
        message = (
            "分钟下载利用率回落：轮次=%.1fs/%.0fs(%.0f%%) 连续%d轮低于阈值，"
            "档位回落至 connections=%d rps=%.1f（档位 +%d）"
            % (elapsed, interval, elapsed_ratio * 100, threshold,
               self._effective_connections, self._effective_rps,
               self._raise_bonus))
        logger.info("%s", message)
        self._emit_event({
            "gate": GATE,
            "rule": "adaptive_relax",
            "message": message,
            "round_seconds": round(elapsed, 3),
            "interval_seconds": interval,
            "elapsed_ratio": round(elapsed_ratio, 4),
            "effective_connections": self._effective_connections,
            "effective_max_req_per_second": self._effective_rps,
            "auto_raised_tiers": self._raise_bonus,
            "at": now_text,
        })

    def _emit_event(self, payload: dict) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(payload)
        except Exception:  # noqa: BLE001 — 告警投递失败不影响下载
            logger.debug("分钟下载事件投递失败", exc_info=True)

    def _observe_tiers(self, summary: dict, elapsed: float) -> None:
        """分层观测（第 1 步：只记录，不改变请求量/周期/派发集合）。

        每轮按当前 tier map 统计各档代码数、必须 60 秒级的比例，并估算
        「分层后每 interval 的请求量/折算 rps」与实际 rps 对比，落进
        ``summary["tiers"]``（``status().last_summary`` 可见）并打一行日志。
        """
        stats = tier_plan(self._codes, self._tiers,
                          float(self.config.interval_seconds or 0))
        requests = int(summary.get("requests") or 0)
        actual_rps = requests / elapsed if requests > 0 and elapsed > 0 else 0.0
        stats.update({
            "pool": len(self._codes),
            "actual_rps": round(actual_rps, 3),
            "tiering_enabled": bool(self.config.tiering_enabled),
        })
        summary["tiers"] = stats
        self._tier_stats = stats
        if not stats["pool"]:
            return
        logger.info(
            "分钟分层观测：t0=%d t1=%d t2=%d unknown=%d 需60秒=%.0f%% "
            "需求rps=%.1f 实际rps=%.1f 分流=%s",
            stats["t0"], stats["t1"], stats["t2"], stats["unknown"],
            stats["must60_ratio"] * 100,
            stats["required_rps"] if stats["required_rps"] is not None else 0.0,
            actual_rps, "on" if stats["tiering_enabled"] else "off")

    def _ensure_pool(self) -> ThreadPoolExecutor:
        size = self._connections()
        if self._pool is not None and self._pool_size == size:
            return self._pool
        self._shutdown_pool()
        self._pool = ThreadPoolExecutor(
            max_workers=size, thread_name_prefix="minute-dl")
        self._pool_size = size
        logger.info("分钟下载并发池已启用：%d 个连接", size)
        return self._pool

    def _shutdown_pool(self) -> None:
        pool, self._pool = self._pool, None
        self._pool_size = 0
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    def _refresh_codes(self) -> List[str]:
        if self.codes_provider is None:
            return list(self._codes)
        try:
            raw = self.codes_provider()
        except Exception:
            logger.warning("取会话标的清单失败，沿用上一轮清单", exc_info=True)
            return list(self._codes)
        if raw is None:
            # provider 明确表示「本轮清单不可用」（如 DB 抖动）：沿用上一轮，
            # 且不参与下面的自适应档位重算——否则池会瞬间塌到「仅持仓」。
            self._warn_codes_unavailable()
            return list(self._codes)
        # provider 契约二选一：``[code...]``（旧）或 ``{"codes": [...],
        # "tiers": {code: tier}}``（带档位）。缺 ``codes`` 视为本轮不可用。
        # ``tiers`` 缺失/为空/``None`` 视为「本轮拿不到策略周期」：沿用上一轮
        # 档位，不能把空档位当成「全 unknown（必须 60 秒）」（2026-12-25 实测
        # 14:15:57 一轮 unknown=506 需60秒=100%，下一轮即恢复）。
        tiers: Optional[dict] = None
        tiers_available = False
        if isinstance(raw, dict):
            raw_tiers = raw.get("tiers")
            raw = raw.get("codes")
            if raw is None:
                self._warn_codes_unavailable()
                return list(self._codes)
            if isinstance(raw_tiers, dict) and raw_tiers:
                tiers = raw_tiers
                tiers_available = True
            else:
                self._warn_tiers_unavailable()
        raw = list(raw)
        seen = set()
        codes = []
        for item in raw:
            try:
                _, code6 = normalize_code(item)
            except ValueError:
                continue
            if code6 not in seen:
                seen.add(code6)
                codes.append(code6)
        if not codes and self._codes:
            # 空列表与 None 同义：组合/备选池瞬时读空不得把下载池清空——
            # 否则自适应档位会跟着掉到 2/6（2026-11-30 抖动事故的残留路径）。
            self._warn_empty_keep()
            return list(self._codes)
        self._codes = codes
        # 档位与清单同一轮一次性替换（不做跨轮缓存）：策略周期/池成分的改动
        # 最迟 1 个 interval 生效，不需重启会话。例外：本轮档位不可用（空/缺
        # 键）时保留上一轮——空表会把整池算成 unknown（=必须 60 秒），是瞬时
        # 故障被放大成口径错误的路径。
        if tiers_available:
            self._tiers = tiers
        if not codes:
            self._warn_empty_codes()
        return list(codes)

    def _tier_of(self, code: str) -> str:
        """该票的档位；未给出/未知一律 t0（保守：宁可多拉，不可少拉）。"""
        try:
            _, code6 = normalize_code(code)
        except ValueError:
            return TIER_T0
        return self._tiers.get(code6, TIER_T0)

    def _warn_empty_keep(self) -> None:
        """本轮清单为空 → 沿用上一轮（节流告警，避免每轮刷屏）。"""
        now = time.monotonic()
        if now - self._last_unavailable_warn < 60:
            return
        self._last_unavailable_warn = now
        logger.warning(
            "分钟下载：本轮标的清单为空（组合/备选池瞬时读空），沿用上一轮 %d 只",
            len(self._codes))

    def _warn_empty_codes(self) -> None:
        now = time.monotonic()
        if now - self._last_empty_warn < 3600:
            return
        self._last_empty_warn = now
        logger.warning("分钟下载器标的清单为空（组合/备选池未就绪），本轮空转")

    def _warn_codes_unavailable(self) -> None:
        now = time.monotonic()
        if now - self._last_unavailable_warn < 60:
            return
        self._last_unavailable_warn = now
        logger.warning(
            "分钟下载：本轮标的清单不可用（DB 未取到），沿用上一轮 %d 只",
            len(self._codes))

    def _warn_tiers_unavailable(self) -> None:
        """本轮拿不到策略周期 → 沿用上一轮档位（节流告警）。"""
        now = time.monotonic()
        if now - self._last_tiers_warn < 60:
            return
        self._last_tiers_warn = now
        if self._tiers:
            logger.warning(
                "分钟下载：本轮策略周期不可用，档位沿用上一轮 %d 只（不按 "
                "unknown/必须 60 秒重算）", len(self._tiers))
        else:
            logger.info("分钟下载：首次运行尚无档位历史，本轮按 t0 兜底")

    # ------------------------------------------------------------------
    # 单票下载
    # ------------------------------------------------------------------

    def _download_code(self, code: str, mode: str = "backfill") -> dict:
        if mode == "post_close":
            # 盘后补全：数据面全部复用 ``_fill_today_gap``（不复用整日回填 ——
            # 后者每票都查 15 交易日缺日台账并按页重写，2000 只时纯浪费）。
            _market, code6 = normalize_code(code)
            now = self._now()
            result = self._fill_today_gap(
                code6, now.date(), now, claim="post_close")
            result.setdefault("repaired", 0)
            return result
        if mode == "intraday" and self.config.intraday_count:
            result = self._download_intraday(code)
            result["repaired"] = self._repair_for_code(code)
            return result
        market, code6 = normalize_code(code)
        # 标签级回补先做（P0-a 闭环）：与缺日回填共用主站池/限频/停止信号。
        repaired = self._repair_for_code(code6)
        now = self._now()
        today = now.date()
        window_start = today - timedelta(
            days=max(self.config.lookback_trading_days, 1) * 2)
        missing = planned_missing_days(
            code6, window_start, today - timedelta(days=1),
            db_path=self.ledger_db_path)
        if not missing:
            # 昨日及回看区间已齐全：整页回填不再发请求（2026-11-26）。
            # 旧实现即使无缺口也会取整页并 upsert 一遍已存在行（20 万行/轮），
            # 盘前回填窗口引入后属于纯浪费；覆盖台账本就无缺口，跳过不影响语义。
            # 但「台账无缺日」不等于「今天完整」：会话中途启动时今日早段从未
            # 入库（2026-12-25 实测 11:12 启动，103 只只有 11:08 之后的 23 根），
            # 盘中轮又只取最新 intraday_count 根，永远不会自愈 → 这里补一次当日。
            today_fill = self._fill_today_gap(code6, today, now)
            return {"bars": today_fill["bars"],
                    "requests": today_fill["requests"], "empty_days": 0,
                    "repaired": repaired}
        pages = self._pages_needed(missing)

        written = 0
        requests = 0
        fetched_days = set()
        earliest: Optional[date] = None
        latest: Optional[date] = None
        reached_end = False
        for page in range(pages):
            if self._stop.is_set():
                raise DownloadCancelled()
            offset = page * self.config.page_size
            records = self._query(market, code6, offset, self.config.page_size)
            requests += 1
            if not records:
                reached_end = True
                break
            bars = records_to_bars(records)
            written += self.store.upsert_bars(code6, PERIOD, bars)
            days = {rec.day for rec in records}
            fetched_days.update(days)
            page_min, page_max = min(days), max(days)
            earliest = page_min if earliest is None else min(earliest, page_min)
            latest = page_max if latest is None else max(latest, page_max)
            if len(records) < self.config.page_size:
                reached_end = True
                break

        with self._stats_lock:
            self._stats["bars_written"] += written
        empty = 0
        if written:
            covered = self._coverable_days(fetched_days, today, now)
            self._record_coverage(code6, covered)
            empty = self._record_empty(code6, missing, covered, reached_end)
        # 有缺日的票不必再补当日：分页从最新往后取，首轮 800 根 > 全天 240 根，
        # 今日全部 bar 已随上面的 upsert 落库（含会话启动前的早段）。
        return {"bars": written, "requests": requests, "empty_days": empty,
                "repaired": repaired}

    def _fill_today_gap(self, code6: str, today: date,
                        now: datetime, claim: str = "today") -> dict:
        """补齐「今天 09:30 → 当前」的缺口（每票每日一次，计入 rps 限速）。

        只看「缺哪天」会漏掉当日缺口：会话在中途启动时，今日早段从来没被请求
        过，而盘中轮每票只取最新 ``intraday_count`` 根，缺口永不闭合。这里按
        「该票今日已闭合应得根数 − 已入库根数」判断，需要时按当日区间下发一次
        请求（最新 N 根即覆盖今日已闭合段），幂等由 ``upsert_bars`` 的
        ``ON CONFLICT DO UPDATE`` 保证，重复拉只覆盖不重复。

        只做一次：``claim`` 指定记在哪个集合（``"today"`` 盘中补齐 /
        ``"post_close"`` 盘后补全，两个集合互不干扰 —— t2 在 14:47 走过盘中
        路径时不能把 15:00 的补全 claim 掉）；请求失败（含停止信号）时撤销
        记账，让后续回填/补全轮重试，成功/无需补齐则不再回头。
        """
        if not self._claim_today_fill(code6, today, claim=claim):
            return {"bars": 0, "requests": 0, "filled": 0, "empty_days": 0}
        deficit = self._today_missing_labels(code6, today, now)
        if deficit <= 0:
            return {"bars": 0, "requests": 0, "filled": 0, "empty_days": 0}
        expected = len(expected_today_labels(today, now))
        # 多取 _TODAY_FILL_MARGIN 根：源侧最新一根可能正在形成，标签晚于当前分钟。
        count = min(max(expected + _TODAY_FILL_MARGIN, deficit),
                    self.config.page_size)
        market, _code = normalize_code(code6)
        try:
            records = self._query(market, code6, 0, count)
        except DownloadCancelled:
            self._release_today_fill(code6, today, claim=claim)
            raise
        except Exception as exc:  # noqa: BLE001 — 计为单票失败，整轮失败会重试
            # 撤销记账后抛给调用方：本轮记为该票失败，若整轮零写入会被
            # ``run_once`` 撤销当日的「已回填」标记 → 下一轮回填再补一次。
            self._release_today_fill(code6, today, claim=claim)
            logger.warning(
                "分钟当日缺口补齐失败（下一轮重试）code=%s 缺 %d 根：%s",
                code6, deficit, exc)
            raise
        bars = records_to_bars([rec for rec in records if rec.day == today])
        written = self.store.upsert_bars(code6, PERIOD, bars) if bars else 0
        with self._stats_lock:
            self._stats["bars_written"] += written
        # 收盘后补的那一次同样可以登记当日覆盖（盘中不登记，口径同 _coverable_days）。
        self._record_coverage(code6, self._coverable_days({today}, today, now))
        logger.info(
            "分钟当日缺口已补齐：code=%s 缺 %d 根，请求 %d 根（start=0），写入 %d 根",
            code6, deficit, count, written)
        return {"bars": written, "requests": 1, "filled": deficit,
                "empty_days": 0}

    def _today_missing_labels(self, code6: str, today: date,
                              now: datetime) -> int:
        """该票今日「已闭合应得标签」中仍缺席的根数（0 = 无需补齐）。"""
        expected = expected_today_labels(today, now)
        if not expected:
            return 0
        try:
            bars = self.store.bars_between(
                code6, PERIOD, today.isoformat(), today.isoformat())
        except Exception:  # noqa: BLE001 — 单票读失败按「无把握」不补
            logger.warning("当日缺口检查读取失败 code=%s", code6, exc_info=True)
            return 0
        if bars:
            bars, _info = fold_lunch_labels(bars)
        present = {label_of(bar) for bar in bars or []}
        return sum(1 for label in expected if label not in present)

    def _claim_today_fill(self, code6: str, today: date,
                          claim: str = "today") -> bool:
        """占位「该票今日的缺口补齐」（每票每日、每个 claim 集合只允许一次）。"""
        with self._today_fill_lock:
            if self._today_fill_day != today:
                self._today_fill_day = today
                self._today_fill_codes = set()
                self._post_close_fill_codes = set()
            codes = (self._post_close_fill_codes if claim == "post_close"
                     else self._today_fill_codes)
            if code6 in codes:
                return False
            codes.add(code6)
            return True

    def _release_today_fill(self, code6: str, today: date,
                            claim: str = "today") -> None:
        with self._today_fill_lock:
            if self._today_fill_day == today:
                codes = (self._post_close_fill_codes if claim == "post_close"
                         else self._today_fill_codes)
                codes.discard(code6)

    def _intraday_count_for(self, code6: str) -> int:
        """本轮该票取多少根：t0 用 ``intraday_count``，t1 覆盖 5 分钟空档，
        t2 只需今日全量（14:47 一次）。

        分层关闭时逐字等于 ``intraday_count``（与接入前一致）。
        """
        base = int(self.config.intraday_count or 0)
        if not self.config.tiering_enabled:
            return base
        tier = self._tier_of(code6)
        if tier == TIER_T1:
            # 一次请求覆盖两次轮询之间的分钟，避免「轮询之间的分钟没人拉」。
            return max(base, int(T1_INTERVAL_SECONDS // 60) + 2)
        if tier == TIER_T2:
            now = self._now()
            expected = len(expected_today_labels(now.date(), now))
            return min(max(expected + _TODAY_FILL_MARGIN, base),
                       self.config.page_size)
        return base

    def _download_intraday(self, code: str,
                           count: Optional[int] = None) -> dict:
        """盘中轻量轮：单请求取最新 ``intraday_count`` 根，不查缺日台账。

        只登记「已收盘日」的覆盖（当日 15:00 后那一轮），盘中当日不标覆盖——
        覆盖语义仍是「已定型」，与 ``_coverable_days`` 一致。
        ``count`` 缺省按档位计算（t0=``intraday_count``，t1/t2 见
        :meth:`_intraday_count_for`；分层关闭时等于旧口径）。
        """
        market, code6 = normalize_code(code)
        if count is None:
            count = self._intraday_count_for(code6)
        count = min(max(int(count), 1), self.config.page_size)
        records = self._query(market, code6, 0, count)
        if not records:
            return {"bars": 0, "requests": 1, "empty_days": 0}
        bars = records_to_bars(records)
        written = self.store.upsert_bars(code6, PERIOD, bars)
        with self._stats_lock:
            self._stats["bars_written"] += written
        now = self._now()
        covered = self._coverable_days(
            {rec.day for rec in records}, now.date(), now)
        self._record_coverage(code6, covered)
        return {"bars": written, "requests": 1, "empty_days": 0}

    def _pages_needed(self, missing: Sequence[date]) -> int:
        """按缺日跨度估算分页数（1m 约 240 根/日，向上取整后 +1 兜底）。"""
        if not missing:
            return 1
        span_days = max((max(missing) - min(missing)).days + 1, 1)
        bars = span_days * 240
        pages = (bars + self.config.page_size - 1) // self.config.page_size
        # 交易日占比约 5/7，再放宽 1 页，避免节假日把页数估少
        return max(min(pages + 1, 20), 1)

    def _coverable_days(self, fetched: Iterable[date], today: date,
                        now: datetime) -> List[date]:
        """可登记为「已覆盖」的日期：历史日全算；当日仅在收盘后算。"""
        out = []
        closed = now.time() >= _CLOSE_TIME
        for d in sorted(set(fetched)):
            if d < today or (d == today and closed):
                out.append(d)
        return out

    def _record_coverage(self, code6: str, days: Sequence[date]) -> None:
        if not days:
            return
        try:
            ledger.record_coverage(
                code6, PERIOD, ledger.FIELD_ALL, [(d, d) for d in days],
                source=SOURCE, db_path=self.ledger_db_path)
        except Exception:
            logger.warning("分钟覆盖台账登记失败 code=%s", code6, exc_info=True)

    def _record_empty(self, code6: str, missing: Sequence[date],
                      covered: Sequence[date], reached_end: bool) -> int:
        if not missing or not reached_end or not covered:
            return 0
        newest = max(covered)
        harmless = [d for d in missing if d <= newest and d not in set(covered)]
        if not harmless:
            return 0
        try:
            ledger.record_empty_days(
                code6, PERIOD, harmless, source=SOURCE,
                db_path=self.ledger_db_path)
        except Exception:
            logger.warning("分钟空日台账登记失败 code=%s", code6, exc_info=True)
            return 0
        return len(harmless)

    # ------------------------------------------------------------------
    # 缺根台账（收盘后一次：源级可解释缺口）
    # ------------------------------------------------------------------

    def _maybe_scan_label_gaps(self, now: datetime, force: bool = False) -> None:
        """把当日 1m 标签缺口写入台账（每交易日一次，只观测）。

        台账行按「源 + 交易日 + 代码」唯一：``missing`` 是确实缺席的有效标签，
        ``known_lunch_mapping`` 表示缺失的 11:30 由 13:00 跨午休承载（不算真缺），
        ``affects_judgment`` 表示该票当日判定次数与「240 根」不一致（回放按此对齐）。
        干净日不落行（避免每天 251 行噪声）；扫描失败不置标记，下一轮重试。

        ``force=True``（停止会话前）跳过「收盘后 15:05」的时间门，但保留
        「每交易日只扫一次」的幂等：会话在收盘前停止时，末尾那段缺口必须留档，
        否则永远不会被回补计划看到（2026-12-11 14:50–15:00 事故）。

        时点读 ``gap_scan_time``（默认 15:05）：盘后补全开启时默认后移到补全
        结束 +1 分钟，避免把「还没补」记成真缺口。
        """
        if not force and now.time() < self._gap_scan_time:
            return
        today = now.date()
        if self._gap_scan_day == today or not self._is_trading_day(today):
            return
        codes = list(self._codes)
        if not codes:
            return
        try:
            rows, flagged = self.scan_label_gaps(today, codes)
            if rows:
                self.store.upsert_label_gaps(rows)
        except Exception:  # noqa: BLE001 — 台账失败不影响下载主链路
            logger.warning("分钟缺根台账扫描失败（下一轮重试）", exc_info=True)
            return
        self._gap_scan_day = today
        # 扫出的真缺直接进下一轮回补队列（会话仍在线时可当场闭环）。
        self._queue_label_repairs(flagged, today)
        summary = (
            "分钟缺根台账：%s 扫描 %d 只，落行 %d，影响判定 %d"
            % (today, len(codes), len(rows), len(flagged)))
        if flagged:
            logger.warning("%s（示例 %s）", summary, [
                {"code": r["code"], "missing": r["missing"],
                 "lunch": r["known_lunch_mapping"]} for r in flagged[:5]])
            self._emit_event({
                "gate": GATE,
                "rule": "label_gap_ledger",
                "message": summary,
                "trade_date": today.isoformat(),
                "source": SOURCE,
                "codes": len(codes),
                "rows": len(rows),
                "affects_judgment": len(flagged),
                "sample": [
                    {"code": r["code"], "missing": r["missing"],
                     "known_lunch_mapping": r["known_lunch_mapping"],
                     "affects_judgment": r["affects_judgment"]}
                    for r in flagged[:10]],
                "at": now.strftime("%Y-%m-%d %H:%M:%S"),
            })
        else:
            logger.info("%s", summary)

    def scan_label_gaps(self, day: date,
                        codes: Optional[Sequence[str]] = None
                        ) -> Tuple[List[dict], List[dict]]:
        """审计某日自有库 1m 标签（返回 ``(全部落行, 影响判定行)``）。

        13:00 先按源约定折叠（有 11:30 孪生则丢，只有 13:00 则改标 11:30），
        再按「源约定标签集 + 总根数 240」双条件审计。库内无该日数据的票跳过。
        """
        rows: List[dict] = []
        for code in (codes if codes is not None else self._codes):
            try:
                bars = self.store.bars_between(
                    str(code)[:6], PERIOD, day.isoformat(), day.isoformat())
            except Exception:  # noqa: BLE001 — 单票读失败不影响其他票
                logger.warning("缺根台账读取失败 code=%s", code, exc_info=True)
                continue
            if not bars:
                continue
            folded, info = fold_lunch_labels(bars)
            audit = audit_day(SOURCE, day, folded, fold_info=info)
            if (not audit["missing"] and not audit["known_lunch_mapping"]
                    and audit["total_ok"]):
                continue  # 干净日不落行
            audit["code"] = str(code)[:6]
            audit["period"] = PERIOD
            rows.append(audit)
        return rows, [r for r in rows if r["affects_judgment"]]

    # ------------------------------------------------------------------
    # 标签级回补（缺口闭环：按缺标签拉取 + 只写缺失行 + 台账同步）
    # ------------------------------------------------------------------

    def planned_missing_labels(self, code: str, day: date, *,
                               up_to: Optional[datetime] = None,
                               include_empty_day: bool = False) -> List[str]:
        """该票该日缺失的 1m 标签（``HH:MM`` 升序）。

        口径与审计一致：先按源约定折叠 13:00（有 11:30 孪生则丢，只有 13:00
        则改标 11:30 保留），再与「240 个标准标签」求差；跨午休映射承载的
        11:30 属「源级可解释缺口」，不算真缺、不参与回补。

        - ``include_empty_day=False``：库内该日无数据 → 返回空（整天缺失交给
          ``planned_missing_days`` 的整日回填，不在这里逐标签拉）；
        - ``up_to``：只保留严格早于该时刻的标签（盘中只补已闭合分钟）。
        """
        try:
            _market, code6 = normalize_code(code)
        except ValueError:
            return []
        try:
            bars = self.store.bars_between(
                code6, PERIOD, day.isoformat(), day.isoformat())
        except Exception:  # noqa: BLE001 — 单票读失败按无缺口处理
            logger.warning("缺标签计划读取失败 code=%s day=%s", code6, day,
                           exc_info=True)
            return []
        if not bars and not include_empty_day:
            return []
        folded, info = fold_lunch_labels(bars)
        audit = audit_day(SOURCE, day, folded, fold_info=info)
        missing = list(audit.get("unexplained") or [])
        if up_to is not None:
            missing = [m for m in missing if _hhmm_dt(day, m) < up_to]
        return missing

    def _queue_label_repairs(self, flagged: Sequence[dict], day: date) -> None:
        """把扫描出的「影响判定」缺口排进下一轮回补队列。"""
        if not flagged:
            return
        with self._repair_lock:
            for row in flagged:
                code = str(row.get("code") or "")[:6]
                if code:
                    self._pending_repairs.add((code, day))

    def _load_gap_repair_plan(self, now: datetime) -> None:
        """按缺口台账生成「票 → 待补日期」计划（每个交易日一次）。

        台账只用来决定「值得去补」的 (票, 日)；真实缺失标签一律按库内数据
        重算（``planned_missing_labels``），避免台账与库内数据分叉时误补。
        """
        today = now.date()
        if self._gap_plan_day == today:
            return
        start = today - timedelta(
            days=max(self.config.lookback_trading_days, 1) * 2)
        try:
            rows = self.store.label_gaps(
                since=start.isoformat(), until=today.isoformat(),
                source=SOURCE, period=PERIOD)
        except Exception:  # noqa: BLE001 — 台账读失败只跳过本轮计划
            logger.warning("缺口台账读取失败，本轮不做标签回补", exc_info=True)
            self._gap_plan_day = today
            self._gap_repair_plan = {}
            return
        plan: Dict[str, List[date]] = {}
        for row in rows:
            if not row.get("missing"):
                continue
            try:
                day = date.fromisoformat(str(row.get("trade_date"))[:10])
            except ValueError:
                continue
            if day < start:
                continue
            plan.setdefault(str(row.get("code") or "")[:6], []).append(day)
        self._gap_repair_plan = plan
        self._gap_plan_day = today
        if plan:
            logger.info(
                "分钟标签回补计划：%d 只票有历史缺口（回看 %d 交易日），"
                "本轮按票补标签", len(plan), self.config.lookback_trading_days)

    def _repair_for_code(self, code: str) -> int:
        """处理该票的待补 (票, 日)：返回本次实际写入的标签行数。

        待补来源只有两处：台账计划（近 lookback 内「有真缺标签」的票日）与缺口
        扫描产出的待处理队列（含停会话前补扫）。**不主动扫「今天是否缺早段」**：
        盘中缺口由运行中的下载器逐分钟写、停会话后的缺口进台账，
        由「按需补数」接口显式触发，避免每次开会话都额外发一轮请求。
        """
        try:
            _market, code6 = normalize_code(code)
        except ValueError:
            return 0
        now = self._now()
        today = now.date()
        from_plan: Set[date] = set()
        with self._repair_lock:
            for day in self._gap_repair_plan.get(code6) or []:
                from_plan.add(day)
            for item in [p for p in self._pending_repairs if p[0] == code6]:
                from_plan.add(item[1])
                self._pending_repairs.discard(item)
        if not from_plan:
            return 0
        cutoff_today = _minute_floor(now)
        repaired = 0
        for day in sorted(from_plan):
            if day > today:
                continue
            up_to = cutoff_today if day == today else None
            try:
                result = self._backfill_day_labels(
                    code6, day, up_to=up_to, sync_ledger=True)
            except DownloadCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 — 单票补标签失败不拖垮整轮
                self._note_repair_failure(code6, day, exc)
                continue
            repaired += int(result.get("repaired") or 0)
        return repaired

    def _backfill_day_labels(self, code6: str, day: date, *,
                             up_to: Optional[datetime] = None,
                             sync_ledger: bool = True,
                             record_gaps: Optional[bool] = None) -> dict:
        """回补某票某日缺失的 1m 标签（整页按天拉取，只写缺失标签）。

        幂等：存储按 ``(code, period, bar_time)`` 覆盖，重复执行不会产生重复行；
        拉不到该日数据（停牌/未上市/超出主站保留窗口）时不动库、不改台账。

        ``record_gaps``：是否把审计结果写进 ``minute_label_gaps``。``None`` 按
        自动口径判定——历史日或收盘后（>=15:00）才写；盘中（当日未收盘）只补
        数据、不落缺口台账，否则「14:15 补完、15:00 之后那半小时」会被当成
        真缺口永久留在台账里。
        """
        if record_gaps is None:
            now = self._now()
            record_gaps = day < now.date() or now.time() >= _CLOSE_TIME
        sync_ledger = bool(sync_ledger and record_gaps)
        missing = self.planned_missing_labels(
            code6, day, up_to=up_to, include_empty_day=True)
        if not missing:
            if sync_ledger:
                self._refresh_gap_row(code6, day)
            return {"repaired": 0, "requests": 0, "missing": [],
                    "found": True}
        market, _code = normalize_code(code6)
        records, requests = self._fetch_day_records(market, code6, day)
        if not records:
            if sync_ledger:
                self._refresh_gap_row(code6, day)
            self._note_repair_failure(code6, day, "day_not_found")
            return {"repaired": 0, "requests": requests, "missing": missing,
                    "found": False}
        prefix = day.isoformat()
        wanted = {"%s %s" % (prefix, hhmm) for hhmm in missing}
        bars = [bar for bar in records_to_bars(records)
                if normalize_bar_time(bar) in wanted]
        written = self.store.upsert_bars(code6, PERIOD, bars) if bars else 0
        with self._stats_lock:
            self._stats["bars_written"] += written
        with self._repair_lock:
            self._repair_stats["attempted"] += len(missing)
            self._repair_stats["repaired"] += written
            self._repair_stats["last_labels"] = len(missing)
            self._repair_stats["last_at"] = self._now().strftime(
                "%Y-%m-%d %H:%M:%S")
            self._repair_stats["last_error"] = ""
        if sync_ledger:
            self._refresh_gap_row(code6, day, repaired=missing)
        if written:
            logger.info(
                "分钟标签已回补：code=%s day=%s 缺失 %d 根，写入 %d 根",
                code6, day, len(missing), written)
        return {"repaired": written, "requests": requests, "missing": missing,
                "found": True}

    def _fetch_day_records(self, market: int, code6: str, day: date
                           ) -> Tuple[List[BarRecord], int]:
        """从最新一页起向前翻页，直到页内最早日 <= ``day``（最多 N 页）。"""
        collected: List[BarRecord] = []
        requests = 0
        offset = 0
        page_size = self.config.page_size
        for _ in range(max(1, _MAX_REPAIR_PAGES)):
            if self._stop.is_set():
                raise DownloadCancelled()
            page = self._query(market, code6, offset, page_size)
            requests += 1
            if not page:
                break
            collected.extend(rec for rec in page if rec.day == day)
            if min(rec.day for rec in page) <= day:
                break
            if len(page) < page_size:
                break
            offset += page_size
        return collected, requests

    def _refresh_gap_row(self, code6: str, day: date, *,
                         repaired: Optional[Sequence[str]] = None) -> None:
        """回补后重审计并同步台账：仍缺 → 更新 + 记 repaired_at；已齐 → 删行。"""
        now = self._now()
        try:
            rows, _flagged = self.scan_label_gaps(day, [code6])
            if rows:
                self.store.upsert_label_gaps(rows)
                for row in rows:
                    self.store.mark_label_gap_repaired(
                        day.isoformat(), code6,
                        source=str(row.get("source") or SOURCE),
                        period=PERIOD,
                        labels=list(repaired or row.get("unexplained") or []),
                        at=now.strftime("%Y-%m-%d %H:%M:%S"))
                return
            bars = self.store.bars_between(
                code6, PERIOD, day.isoformat(), day.isoformat())
            if not bars:
                # 上游该日确实没有数据（停牌/未上市）：保留台账行，不登记覆盖。
                return
            self.store.delete_label_gaps(
                day.isoformat(), code=code6, source=SOURCE, period=PERIOD)
            if day < now.date() or now.time() >= _CLOSE_TIME:
                self._record_coverage(code6, [day])
        except Exception:  # noqa: BLE001 — 台账同步失败不影响已写入的数据
            self._note_repair_failure(code6, day, "ledger_sync_failed")

    def _note_repair_failure(self, code6: str, day: date, exc) -> None:
        text = exc if isinstance(exc, str) else "%s: %s" % (
            type(exc).__name__, exc)
        with self._repair_lock:
            self._repair_stats["failed"] += 1
            self._repair_stats["last_error"] = "%s %s %s" % (code6, day, text)
        logger.warning("分钟标签回补失败 code=%s day=%s：%s", code6, day, text)

    # ------------------------------------------------------------------
    # 按需补数（手动触发；不启动线程、不用轮次锁）
    # ------------------------------------------------------------------

    def throttle_for_live(self, connections: int = 1, rps: float = 2.0) -> None:
        """给实盘让路：收敛成低连接/低速率（手动补数 = P2 语义）。

        7709 直连不走 TQ 通道，``tdx_priority(P2)`` 对真实请求没有闸门作用；
        真正「让行实盘 P0」的手段是把自己的连接数与速率压下来。
        """
        self.config.adaptive_enabled = False
        self.config.connections = max(int(connections), 1)
        self.config.max_req_per_second = max(float(rps), 0.0)
        self._apply_adaptive(0)

    def backfill_on_demand(self, codes: Sequence[str], days: Sequence[date], *,
                           up_to: Optional[datetime] = None,
                           record_gaps: Optional[bool] = None) -> dict:
        """按需补数：补指定标的在指定交易日的缺日与同日缺标签。

        - 历史日整日可补；当日只补「已闭合且早于 ``up_to``（默认当前整分钟）」
          的标签，绝不动正在形成的分钟；
        - 整天缺失（含库内完全没有该日）也走同一路径：缺标签集合 = 该日全部
          标准标签，拉回后只写缺失行；
        - 幂等、可重复执行；单票失败只计数，不影响其他标的；
        - ``record_gaps`` 语义同 :meth:`_backfill_day_labels`（``None`` = 自动：
          历史日/收盘后才写缺口台账，盘中不写以免把未收盘当成缺口）。
        """
        now = self._now()
        cutoff = _minute_floor(now) if up_to is None else up_to
        target_days = sorted({d for d in days if d <= now.date()})
        result = {
            "codes": 0, "days": [d.isoformat() for d in target_days],
            "requests": 0, "bars": 0, "repaired": 0, "still_missing": 0,
            "failures": 0, "results": [],
        }
        seen: Set[str] = set()
        for raw in codes or []:
            try:
                _market, code6 = normalize_code(raw)
            except ValueError:
                continue
            if code6 in seen:
                continue
            seen.add(code6)
            result["codes"] += 1
            item = {"code": code6, "days": [], "repaired": 0,
                    "still_missing": 0}
            for day in target_days:
                day_cutoff = cutoff if day == now.date() else None
                if day_cutoff is not None and day_cutoff <= datetime.combine(
                        day, dt_time(9, 31)):
                    continue  # 当日还没有任何已闭合标签
                try:
                    outcome = self._backfill_day_labels(
                        code6, day, up_to=day_cutoff, sync_ledger=True,
                        record_gaps=record_gaps)
                except DownloadCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001 — 单票失败不影响其他票
                    result["failures"] += 1
                    self._note_repair_failure(code6, day, exc)
                    continue
                result["requests"] += int(outcome.get("requests") or 0)
                result["bars"] += int(outcome.get("bars") or 0)
                result["repaired"] += int(outcome.get("repaired") or 0)
                item["repaired"] += int(outcome.get("repaired") or 0)
                left = self.planned_missing_labels(
                    code6, day, up_to=day_cutoff, include_empty_day=True)
                item["still_missing"] += len(left)
                result["still_missing"] += len(left)
                if outcome.get("missing"):
                    item["days"].append({
                        "trade_date": day.isoformat(),
                        "missing_before": len(outcome.get("missing") or []),
                        "missing_after": len(left),
                        "found": bool(outcome.get("found")),
                    })
            if item["days"] or item["repaired"]:
                result["results"].append(item)
        return result

    # ------------------------------------------------------------------
    # 网络
    # ------------------------------------------------------------------

    def _query(self, market: int, code6: str, start: int,
               count: int) -> List[BarRecord]:
        attempts = self.config.retry_times + 1
        errors: List[str] = []
        for attempt in range(attempts):
            # 失败即换站：本次尝试内不重撞已失败的站，由 HostPool 按承担量轮换。
            tried: Set[Tuple[str, int]] = set()
            while True:
                cand = self.host_pool.pick(exclude=tried)
                if cand is None:
                    break
                host, port = cand
                tried.add(cand)
                if self._stop.is_set():
                    raise DownloadCancelled()
                self._limiter.acquire()
                t0 = time.monotonic()
                try:
                    records = self._request_bars(
                        host, port, market, code6, start, count)
                except Exception as exc:  # noqa: BLE001 - 换主站重试
                    self.host_pool.report_failure(host, port, str(exc))
                    with self._stats_lock:
                        self._stats["failed_requests"] += 1
                    errors.append("%s:%d %s" % (host, port, exc))
                    continue
                self.host_pool.report_success(
                    host, port, (time.monotonic() - t0) * 1000.0)
                with self._stats_lock:
                    self._stats["requests"] += 1
                return records
            if attempt < attempts - 1:
                self._wait(self.config.retry_backoff_seconds * (2 ** attempt))
        self._set_last_error("全部主站失败: %s" % "; ".join(errors[-3:]))
        raise DownloadError(self._last_error)

    def _probe_hosts(self, full: bool = False) -> None:
        """站点健康复测：隔离中/探活失败/长期未成功的优先。

        ``full=True`` 为当日首轮全量探活；其余轮次最多 2 个，避免拖慢盘中。
        探活走独立短连接（协议握手），不占盘中请求配额；成功即解除隔离、
        刷新延迟并回到轮换池，失败只记录而不放真实流量进去。
        """
        if self._probe is None and self._request is not None:
            return  # 注入了 request_fn 的单测/离线环境不做真实网络探活
        try:
            targets = self.host_pool.probe_targets()
        except Exception:  # noqa: BLE001 — 复测计划失败不影响下载
            logger.warning("主站复测计划生成失败", exc_info=True)
            return
        limit = len(targets) if full else _PROBE_BATCH_PER_ROUND
        for host, port in targets[:limit]:
            if self._stop.is_set():
                return
            try:
                latency = self._probe_host(host, port)
            except Exception as exc:  # noqa: BLE001 — 单站复测失败只记录
                self.host_pool.report_probe(host, port, False, error=str(exc))
                logger.debug("主站复测失败 %s:%d %s", host, port, exc)
                continue
            recovered = self.host_pool.report_probe(
                host, port, True, latency_ms=latency)
            if recovered:
                logger.warning(
                    "主站已恢复并回池：%s:%d（探活 %.0fms）", host, port, latency)
                self._emit_event({
                    "gate": GATE,
                    "rule": "host_recovered",
                    "message": "分钟下载主站恢复并回池：%s:%d" % (host, port),
                    "host": "%s:%d" % (host, port),
                    "probe_latency_ms": round(latency, 1),
                    "at": self._now().strftime("%Y-%m-%d %H:%M:%S"),
                })
            else:
                logger.debug(
                    "主站复测通过 %s:%d（探活 %.0fms）", host, port, latency)

    def _probe_host(self, host: str, port: int) -> float:
        """返回探活往返毫秒数；失败抛异常（由调用方记失败）。"""
        if self._probe is not None:
            return float(self._probe(host, port))
        from .protocol import TdxClient

        timeout = min(float(self.config.request_timeout_seconds or 5.0), 2.0)
        t0 = time.monotonic()
        client = TdxClient(host, port, timeout=timeout)
        try:
            client.connect()
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001 — 关闭失败不影响探活结论
                pass
        return (time.monotonic() - t0) * 1000.0

    def _request_bars(self, host: str, port: int, market: int, code6: str,
                      start: int, count: int) -> List[BarRecord]:
        if self._request is not None:
            return list(self._request(
                host, port, market, code6, start, count) or [])
        # 同一工作线程对同一主站复用一个 socket；线程间绝不共享连接。
        key = (threading.get_ident(), host, port)
        with self._clients_lock:
            client = self._clients.get(key)
        if client is None:
            from .protocol import TdxClient

            client = TdxClient(
                host, port,
                timeout=self.config.request_timeout_seconds)
            client.connect()
            with self._clients_lock:
                self._clients[key] = client
        try:
            return client.query_bars(market, code6, start, count)
        except Exception:
            try:
                client.close()
            finally:
                with self._clients_lock:
                    self._clients.pop(key, None)
            raise

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------

    def status(self) -> dict:
        with self._stats_lock:
            stats = dict(self._stats)
            last_error = self._last_error
        with self._util_lock:
            util = dict(self._util)
        with self._repair_lock:
            repairs = dict(self._repair_stats)
            pending = len(self._pending_repairs)
            plan_days = sum(len(v) for v in self._gap_repair_plan.values())
        with self._post_close_lock:
            post_close = dict(self._post_close_stats)
            post_close.update({
                "done": len(self._post_close_done),
                "pending": len(self._post_close_pending),
                "day": (self._post_close_day.isoformat()
                        if self._post_close_day else None),
                "enabled": bool(self.config.post_close_fill_enabled),
            })
        alive = self.running
        now = self._now()
        last_round_age = self._seconds_since_last_round(now)
        interval = float(self.config.interval_seconds or 0)
        # 存活但超过 3 个轮询间隔没有产出 → 视为卡死（区别于线程已死）。
        stalled = bool(
            alive and last_round_age is not None
            and last_round_age > max(3.0 * interval, 30.0))
        pool_size = len(self._codes)
        cfg = self.config
        sizing = sizing_for_pool(
            pool_size, connections_max=cfg.connections_max,
            max_req_per_second_max=cfg.max_req_per_second_max,
            tier_bonus=self._raise_bonus) if cfg.adaptive_enabled else {
                "tier_index": None, "base_tier_index": None, "tier": "manual",
                "connections": self._effective_connections,
                "max_req_per_second": self._effective_rps,
                "single_host_sustainable": None,
                "note": "adaptive_enabled=false（人工配置）",
            }
        util.update({
            "rps_cap": self._effective_rps,
            "interval_seconds": interval,
            "effective_connections": self._effective_connections,
            "effective_max_req_per_second": self._effective_rps,
            "tier_index": sizing.get("tier_index"),
            "auto_raised_tiers": self._raise_bonus,
            "max_raise_tiers": int(cfg.max_raise_tiers),
            "explicit_override": (cfg.connections is not None
                                  or cfg.max_req_per_second is not None),
        })
        return {
            "running": alive,
            "alive": alive,
            "stalled": stalled,
            "rounds": self._rounds,
            "last_round_at": self._last_round_at,
            "last_round_age_seconds": (
                int(last_round_age) if last_round_age is not None else None),
            "thread_error": self._thread_error or None,
            "codes": len(self._codes),
            "pool_codes": list(self._codes),
            # 分层观测（只读）：最近一轮的各档代码数与估算需求 rps。
            "tiers": dict(self._tier_stats),
            # 盘后补全记账（三层记账之二）：本轮/累计 attempted/filled/failed。
            "post_close": post_close,
            "last_summary": dict(self._last_summary),
            "store": str(self.store.path),
            "ledger": str(self.ledger_db_path) if self.ledger_db_path else None,
            "requests": stats["requests"],
            "failed_requests": stats["failed_requests"],
            "bars_written": stats["bars_written"],
            "last_error": last_error,
            "label_repairs": {
                **repairs,
                "pending": pending,
                "planned": plan_days,
                "gap_scan_day": (self._gap_scan_day.isoformat()
                                 if self._gap_scan_day else None),
            },
            "hosts": self.host_pool.snapshot(),
            "hosts_summary": self.host_pool.summary(),
            # 交易时段门控：state 为 active/pre_open_backfill 之外时本轮不请求、不写库。
            "gate": {
                "state": self._last_gate_state,
                "window": [self._window_start.strftime("%H:%M"),
                           self._window_end.strftime("%H:%M")],
                "pre_open_backfill_window": (
                    [self._pre_open_backfill_start.strftime("%H:%M"),
                     self._window_start.strftime("%H:%M")]
                    if self._pre_open_backfill_start else None),
                "calendar": self._calendar_mode,
            },
            "config": {
                "lookback_trading_days": cfg.lookback_trading_days,
                "interval_seconds": cfg.interval_seconds,
                "page_size": cfg.page_size,
                "adaptive_enabled": bool(cfg.adaptive_enabled),
                # 生效值（自适应或人工覆盖后的真实值）。
                "max_req_per_second": self._effective_rps,
                "connections": self._effective_connections,
                # 原始配置值（None = 交给自适应）。
                "configured_max_req_per_second": cfg.max_req_per_second,
                "configured_connections": cfg.connections,
                "connections_max": cfg.connections_max,
                "max_req_per_second_max": cfg.max_req_per_second_max,
                "window_start": cfg.window_start,
                "window_end": cfg.window_end,
                # 分层/盘后补全（默认关闭）：只在打开后才改变派发集合。
                "tiering_enabled": bool(cfg.tiering_enabled),
                "post_close_fill_enabled": bool(cfg.post_close_fill_enabled),
                "post_close_fill_batch": int(cfg.post_close_fill_batch),
                "gap_scan_time": self._gap_scan_time.strftime("%H:%M"),
            },
            "utilization": util,
            "sizing": {
                "pool_size": pool_size,
                **sizing,
                "table": sizing_table(
                    connections_max=cfg.connections_max,
                    max_req_per_second_max=cfg.max_req_per_second_max),
            },
        }

    def _seconds_since_last_round(self, now: datetime) -> Optional[float]:
        """距最近一轮完成（未完成过则距启动）的秒数；无启动时刻 → None。"""
        ref_text = self._last_round_at
        ref: Optional[datetime] = None
        if ref_text:
            try:
                ref = datetime.strptime(ref_text, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                ref = None
        if ref is None:
            ref = self._started_at
        if ref is None:
            return None
        return max((now - ref).total_seconds(), 0.0)

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        from core.engine.live.timing import now_shanghai

        return now_shanghai()


def _parse_hhmm(value, default: dt_time) -> dt_time:
    """解析 ``HH:MM``（兼容 ``HHMM``）；非法值回落到默认窗口。"""
    text = str(value or "").strip()
    for fmt in ("%H:%M", "%H%M"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    return default


def _shift_hhmm(value: dt_time, minutes: int) -> dt_time:
    """``HH:MM`` 时刻平移若干分钟（跨午夜回绕）。"""
    return (datetime.combine(date.min, value)
            + timedelta(minutes=int(minutes))).time()


def _hhmm_dt(day: date, hhmm: str) -> datetime:
    """``(day, "HH:MM")`` → datetime；非法值返回 ``datetime.min``（排序靠前）。"""
    try:
        hh, mm = str(hhmm).split(":")[:2]
        return datetime.combine(day, dt_time(int(hh), int(mm)))
    except (TypeError, ValueError):
        return datetime.min


def _minute_floor(now: datetime) -> datetime:
    """当前分钟桶起点（标签严格早于它才算「已闭合且早于当前分钟」）。"""
    return now.replace(second=0, microsecond=0)


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

def _float(value, default: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


def _float0(value, default: float) -> float:
    """同 :func:`_float`，但保留显式 0（0 有明确语义时用：0=不等待退避/不隔离）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if v >= 0 else default


def _optional_int(value) -> Optional[int]:
    if value is None or str(value).strip() == "":
        return None
    try:
        v = int(value)
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


def _clamp_connections(value) -> Optional[int]:
    """显式连接数夹取到 [1, 16]；``None`` 保留给「按池规模自适应」。"""
    v = _optional_int(value)
    if v is None:
        return None
    return min(max(v, 1), 16)


def _optional_float(value) -> Optional[float]:
    if value is None or str(value).strip() == "":
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


def _bool(value, default: bool) -> bool:
    if value is None or str(value).strip() == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _ratio(value, default: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return min(max(v, 0.0), 1.0)


__all__ = [
    "DownloadConfig", "MinuteDownloadService", "RateLimiter",
    "planned_missing_days", "sizing_for_pool", "sizing_table",
    "SIZING_TIERS", "SOURCE", "PERIOD",
]
