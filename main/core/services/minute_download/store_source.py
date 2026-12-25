"""实盘优先读取层：自有分钟存储优先，取不到/落后即原样委托内层。

**不改** ``NativeMinuteDispatcher`` 的任何既有语义——本类只做包装：

- ``query_quotes_batch`` 先查自有存储（只取 ``label <= now`` 且已定型的已闭合
  bar；``updated_at < 标签`` 的最后一根视为未写完，等下一轮落库定型再判定；
  ``quality < 1`` 的快照合成行一律不取——快照 bar 只补缺口/影子对照，不进判定）；
- 只有当该票最新已闭合标签不落后于「当前期望闭合桶」超过
  ``frontier_max_lag`` 根时才采用存储结果；
- 其余情况（空、落后、存储异常、非 1m 周期）整批/逐票**原样委托 inner**，
  inner 的日志、回落事件、健康状态都不受影响；
- ``minute_health`` 直接暴露 inner 的健康态，避免两套口径打架。

判定口径与 ``NativeMinuteDispatcher`` 一致：标签=分钟桶终点，只看标签
<= 当前墙钟的 bar；非交易时段不要求「新鲜」（取上一时段收盘数据即可）。
13:00 不是有效 1m 标签（下午首根是 13:01）：按源约定折叠——同日已有 11:30
孪生则丢 13:00；只有 13:00 则改标为 11:30 保留（该行承载 11:29–11:30）。
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional

from core.engine.bar_poller import BAR_CLOSED_FLAG, parse_bar_time
from core.engine.live.minute_labels import fold_lunch_labels
from core.engine.live.native_minute import closed_bars
from core.engine.live.snapshot_bars import default_in_session
from core.engine.live.timing import now_shanghai

from .store import MIN_JUDGEABLE_QUALITY, MinuteStore

logger = logging.getLogger(__name__)

PERIOD_1M = "1m"


def _parse_updated_at(value) -> Optional[datetime]:
    """解析存储行的 ``updated_at``（ISO，naive 上海时间）；不可解析 → None。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


class StoreFirstMinuteDispatcher:
    """``NativeMinuteDispatcher`` 的优先读包装（默认关闭，可无残留回退）。"""

    def __init__(
        self,
        inner,
        store: MinuteStore,
        clock: Callable[[], datetime] = now_shanghai,
        frontier_max_lag: int = 1,
        in_session: Callable[[datetime], bool] = default_in_session,
        pool_codes_provider: Optional[Callable[[], Optional[Iterable[str]]]] = None,
    ) -> None:
        self._inner = inner
        self._store = store
        self._clock = clock
        self.frontier_max_lag = max(int(frontier_max_lag), 0)
        self._in_session = in_session
        # 下载池标的提供者（返回 6 位代码集合）；用于识别「引擎在轮询、但下载池
        # 未覆盖」的票——这类票只能走 inner/快照，必须可观测而不是静默。
        self._pool_codes_provider = pool_codes_provider
        self._coverage_lock = threading.Lock()
        self._coverage: dict = {
            "requested": 0, "in_pool": 0, "outside_pool": 0,
            "outside_codes": [], "pool_known": False,
        }
        self._coverage_key: Optional[tuple] = None
        # 实际生效层级计数：store=自有库命中，inner=(原生/快照)委托。只做观测。
        self._routes = {"requests": 0, "store": 0, "inner": 0}
        # 供保护窗兜底守卫判断的只读状态（库读失败 / 落后 / 空）。
        self._state_lock = threading.Lock()
        self._state: dict = {
            "last_query_at": None,
            "last_lag_minutes": None,
            "last_read_error_at": None,
            "last_ok_at": None,
            "read_errors_total": 0,
            "codes": 0,
            "fresh": 0,
            "stale": 0,
            "last_error": "",
        }

    @property
    def bars_explicitly_completed(self) -> bool:
        """如实转述内层「返回窗口内每根都已是闭合 bar」的能力声明。

        本层自有库路径返回的每一根都由 :meth:`_judgeable_bars` 证明已闭合
        （标签 <= 墙钟 且 ``updated_at >= 标签``），并逐根标 ``bar_closed``
        （``core.engine.bar_poller.BAR_CLOSED_FLAG``）；委托给内层的那部分仍是
        内层原样返回——QMT 掘金桥（``HttpBridgeDispatcher``）/ 通达信 TQ 的最后一根
        很可能是**仍在形成中**的 bar。

        此前硬写 ``True`` 的后果：内层最后一根未闭合 bar 被 BarPoller 当已闭合，
        直接进入公式信号与风控判定（未收盘的部分数据当当前 bar 用）。整批能力只能
        取内层声明：内层没有该属性或为 False → 本层必须 False，逐根闭合信息由
        ``bar_closed`` 标记传递，不靠整批声明「以偏概全」。
        """
        return bool(getattr(self._inner, "bars_explicitly_completed", False))

    @property
    def supports_batch_quote(self) -> bool:
        """如实转述内层批量能力：内层**实现了** ``query_quotes_batch`` 且**声明**
        支持，才为 True。

        此前硬编码 ``True`` 的后果：QMT 内层是 ``HttpBridgeDispatcher``（无批量
        方法），BarPoller 仍走批量分支 → ``AttributeError`` → 一条「批量行情不可用
        ～回退逐只」告警，每会话必撞一次。能力声明必须由内层决定。
        """
        return bool(
            callable(getattr(self._inner, "query_quotes_batch", None))
            and getattr(self._inner, "supports_batch_quote", False)
        )

    def __getattr__(self, name: str):
        """批量家族方法透传：内层有的 ``*_batch`` 方法直接代理下去。

        包装层不再「声明了却不代理」——凡是内层实现的批量接口，调用方经本层调用
        时行为与直连内层一致；内层没有则照常抛 AttributeError（结构性不支持）。
        """
        if name.endswith("_batch"):
            inner = self.__dict__.get("_inner")
            if inner is not None and hasattr(inner, name):
                return getattr(inner, name)
        raise AttributeError(
            "%s object has no attribute %r" % (type(self).__name__, name))

    @property
    def minute_health(self):
        """健康口径完全沿用内层（不新造第二套判定）。"""
        return getattr(self._inner, "minute_health", None)

    @property
    def synthesizer(self):
        """内层快照合成器（``MarketDataService`` 自动发现聚合兜底用）。"""
        return getattr(self._inner, "synthesizer", None)

    @property
    def source_chain(self):
        """内层取源优先级（本类恒为链首「自有库」）。"""
        inner = getattr(self._inner, "source_chain", None)
        if inner is None:
            return None
        return ("store",) + tuple(inner)

    def query_quotes_batch(
        self, codes, period: str = PERIOD_1M, count: int = 10,
    ) -> Dict[str, list]:
        want = [str(c) for c in (codes or [])]
        if str(period) == PERIOD_1M and want:
            self._note_coverage(want)
        if str(period) != PERIOD_1M or not want:
            return self._delegate(want, period, count)
        n = max(int(count or 10), 2)
        now = self._clock()
        out: Dict[str, list] = {}
        stale: List[str] = []
        lags: List[int] = []
        read_error = False
        for code in want:
            bars, fresh, lag, failed = self._judge(code, n, now)
            read_error = read_error or failed
            if lag is not None:
                lags.append(lag)
            if fresh:
                out[code] = bars
            else:
                stale.append(code)
        self._note_query(now, len(want), len(want) - len(stale),
                         len(stale), lags, read_error)
        if stale:
            try:
                delegated = self._delegate(stale, period, count)
            except Exception:
                # 存储没命中又不该吞掉内层异常：按原样抛出，保持行为可观测。
                raise
            out.update(delegated or {})
        with self._coverage_lock:
            self._routes["requests"] += len(want)
            self._routes["store"] += len(want) - len(stale)
            self._routes["inner"] += len(stale)
        return {code: out.get(code, []) for code in want}

    def query_quote(self, code: str, period: str = PERIOD_1M,
                    count: int = 10) -> list:
        """逐只取数：同一套 store 优先/新鲜度闸，但委托只走内层**单只**接口。

        BarPoller 在「批量运行时失败」后回退逐只时会调到这里。此时不能再委托
        内层批量方法——同一个失败会原地重放，兜底形同虚设；必须走 ``query_quote``。
        """
        want = str(code)
        if str(period) != PERIOD_1M:
            return self._delegate_single(want, period, count)
        self._note_coverage([want])
        n = max(int(count or 10), 2)
        now = self._clock()
        bars, fresh, lag, failed = self._judge(want, n, now)
        self._note_query(now, 1, 1 if fresh else 0, 0 if fresh else 1,
                         [lag] if lag is not None else [], failed)
        with self._coverage_lock:
            self._routes["requests"] += 1
            self._routes["store" if fresh else "inner"] += 1
        return bars if fresh else self._delegate_single(want, period, count)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _judge(self, code: str, count: int,
               now: datetime) -> tuple[List[dict], bool, Optional[int], bool]:
        """单票判定（批量/逐只共用）：``(bars, 是否新鲜, lag, 库读失败)``。"""
        bars, failed = self._read_store(code, count, now)
        lag = self._lag_minutes(bars, now)
        return bars, bool(bars) and self._is_fresh(bars, now, lag=lag), lag, failed

    def _read_store(self, code: str, count: int,
                    now: datetime) -> tuple[List[dict], bool]:
        """读存储并只保留可判定的已闭合 bar；任何异常都按「未命中」处理。

        返回 ``(bars, failed)``：``failed`` 供保护窗兜底守卫识别「库读失败」。
        """
        try:
            raw = self._store.recent_bars(code, PERIOD_1M, count + 2,
                                          with_meta=True)
        except Exception:
            logger.warning("分钟存储读取失败 code=%s（回落内层）", code,
                           exc_info=True)
            self._note_read_error()
            return [], True
        # 13:00 按源约定折叠：有 11:30 孪生 → 丢 13:00；只有 13:00 → 改标为
        # 11:30（区间 11:29–11:30）保留，不能把该分钟丢掉。
        folded, _info = fold_lunch_labels(raw or [])
        return self._judgeable_bars(folded, now)[-count:], False

    @staticmethod
    def _judgeable_bars(raw: List[dict], now: datetime) -> List[dict]:
        """过滤到「可进入判定」的 1m bar（三道闸，任一不过即丢弃）。

        1. 标签 <= 墙钟（未闭合桶不判定，与原生源同口径）；
        2. 13:00 不是有效 1m 标签（A 股下午首根是 13:01）。调用方已用
           :func:`fold_lunch_labels` 按源约定处理过（孪生丢弃 / 改标 11:30），
           这里只做兜底剔除——正常路径不会命中；
        3. 剔除未定型根：``updated_at < 标签`` 说明该行最后一次落库发生在该分钟
           结束之前（盘前预置 / 形成中），内容可能只有前半段，等下一轮写入定型
           后再判定——不能让「标签已到墙钟」冒充「数据已完整」；
        4. 剔除低质量根：``quality < MIN_JUDGEABLE_QUALITY``（快照合成行为 0）。
           快照 bar 无 ``amount``、close 是最后采样价且可能整段冻结，只能补缺口/
           影子对照——若放进来会被 ``updated_at >= 标签`` 误判成「真 bar 已定型」
           直接送进信号与风控。老库行（迁移前）读出来是 2，不受影响。
        """
        out: List[dict] = []
        for bar in closed_bars(raw or [], now):
            label = parse_bar_time(bar)
            if label is None:
                continue
            if label.hour == 13 and label.minute == 0:
                continue
            updated_at = _parse_updated_at(bar.get("updated_at"))
            if updated_at is not None and updated_at < label:
                continue
            quality = bar.get("quality")
            if quality is not None and int(quality) < MIN_JUDGEABLE_QUALITY:
                continue
            bar = dict(bar)
            bar.pop("updated_at", None)
            bar.pop("quality", None)
            # 逐根声明「该 bar 已闭合」（标签 <= 墙钟 且已定型）：BarPoller 据此
            # 把最新一根也纳入完成集合，不必等下一根确认，也不会收盘丢最后一根。
            bar[BAR_CLOSED_FLAG] = True
            # 来源标注：判定价/事件可据此区分「自有库」与内层快照/本地。
            bar["price_source"] = "store"
            out.append(bar)
        return out

    def _lag_minutes(self, bars: List[dict], now: datetime) -> Optional[int]:
        """最新已闭合 bar 相对当前分钟桶的落后分钟数；无 bar → None。"""
        if not bars:
            return None
        labels = [t for t in (parse_bar_time(b) for b in bars) if t is not None]
        if not labels:
            return None
        if not self._in_session(now):
            return 0
        expected = now.replace(second=0, microsecond=0)
        return max(0, int((expected - max(labels)).total_seconds() // 60))

    def _is_fresh(self, bars: List[dict], now: datetime,
                  lag: Optional[int] = None) -> bool:
        if not bars:
            return False
        if lag is None:
            lag = self._lag_minutes(bars, now)
        if lag is None:
            return False
        # 非交易时段（午休/收盘/非交易日）不要求新鲜：上一时段数据即最优。
        if not self._in_session(now):
            return True
        return lag <= self.frontier_max_lag

    def _delegate(self, codes: List[str], period: str,
                  count: int) -> Dict[str, list]:
        """委托内层取数：有批量方法就整批代理，没有就逐只 ``query_quote``。

        内层实现了 ``query_quotes_batch``（TdxTq / 快照 / 本地链）→ 整批一次调用，
        内层的日志、层级回落事件、健康状态完全不变；内层没有该方法（QMT
        ``HttpBridgeDispatcher``）→ 逐只 ``query_quote``，**不**再以
        ``AttributeError`` 冒充「运行时批量失败」。
        """
        batch = getattr(self._inner, "query_quotes_batch", None)
        if callable(batch):
            return batch(codes, period, count)
        single = getattr(self._inner, "query_quote", None)
        if not callable(single):
            raise AttributeError(
                "%s 既无 query_quotes_batch 也无 query_quote，无法取数"
                % type(self._inner).__name__)
        return {code: single(code, period=period, count=count) for code in codes}

    def _delegate_single(self, code: str, period: str, count: int) -> list:
        """单票委托：优先内层 ``query_quote``（批量失败后的逐只兜底真正能取到数）。

        内层只有批量方法时退化为「单票批量」，与直连内层等价。
        """
        single = getattr(self._inner, "query_quote", None)
        if callable(single):
            return single(code, period=period, count=count)
        batch = getattr(self._inner, "query_quotes_batch", None)
        if callable(batch):
            return (batch([code], period, count) or {}).get(code, [])
        raise AttributeError(
            "%s 既无 query_quote 也无 query_quotes_batch，无法取数"
            % type(self._inner).__name__)

    # ------------------------------------------------------------------
    # 只读状态（保护窗兜底守卫据此判断「库读失败 / 落后 / 空」）
    # ------------------------------------------------------------------

    def _note_read_error(self) -> None:
        now_text = self._clock().strftime("%Y-%m-%d %H:%M:%S")
        with self._state_lock:
            self._state["last_read_error_at"] = now_text
            self._state["read_errors_total"] += 1
            self._state["last_error"] = "read_failed"

    def _note_query(self, now: datetime, codes: int, fresh: int, stale: int,
                    lags: List[int], read_error: bool) -> None:
        now_text = now.strftime("%Y-%m-%d %H:%M:%S")
        with self._state_lock:
            state = self._state
            state["last_query_at"] = now
            state["codes"] = codes
            state["fresh"] = fresh
            state["stale"] = stale
            # 有数据取最大 lag（最差票）；整批无数据 → None（等同「库空」）。
            state["last_lag_minutes"] = max(lags) if lags else None
            if read_error:
                state["last_error"] = state["last_error"] or "read_failed"
            else:
                state["last_ok_at"] = now_text
                state["last_error"] = ""

    def store_state(self) -> dict:
        """只读快照：最近一次库查询的 lag / 失败 / 空覆盖情况。"""
        now = self._clock()
        with self._state_lock:
            state = dict(self._state)
        last_query = state.get("last_query_at")
        age: Optional[float] = None
        if isinstance(last_query, datetime):
            try:
                age = max(0.0, (now - last_query).total_seconds())
            except TypeError:  # naive/aware 混用时不猜测
                age = None
        return {
            "last_query_at": (
                last_query.strftime("%Y-%m-%d %H:%M:%S")
                if isinstance(last_query, datetime) else None),
            "last_query_age_seconds": (
                round(age, 3) if age is not None else None),
            "last_lag_minutes": state.get("last_lag_minutes"),
            "last_read_error_at": state.get("last_read_error_at"),
            "last_ok_at": state.get("last_ok_at"),
            "read_errors_total": state.get("read_errors_total", 0),
            "codes": state.get("codes", 0),
            "fresh": state.get("fresh", 0),
            "stale": state.get("stale", 0),
            "last_error": state.get("last_error", ""),
        }

    # ------------------------------------------------------------------
    # 覆盖缺口观测（下载池之外、只能走 inner/快照的票）
    # ------------------------------------------------------------------

    @staticmethod
    def _code6(code: str) -> str:
        return re.sub(r"\D", "", str(code or ""))[:6]

    def _note_coverage(self, want: List[str]) -> None:
        """记录本轮请求中「不在下载池」的票数；仅在集合变化时打一行日志。"""
        provider = self._pool_codes_provider
        if provider is None:
            return
        try:
            raw = provider()
        except Exception:  # noqa: BLE001 — 覆盖观测失败不影响行情主链路
            logger.debug("下载池标的读取失败（覆盖观测跳过）", exc_info=True)
            return
        if raw is None:
            return
        pool = {self._code6(c) for c in raw if self._code6(c)}
        outside = sorted({self._code6(c) for c in want
                          if self._code6(c) and self._code6(c) not in pool})
        key = tuple(outside)
        with self._coverage_lock:
            self._coverage = {
                "requested": len(want),
                "in_pool": len(want) - len(outside),
                "outside_pool": len(outside),
                "outside_codes": outside[:50],
                "pool_known": True,
            }
            changed = key != self._coverage_key
            self._coverage_key = key
        if changed and outside:
            logger.warning(
                "分钟数据覆盖缺口：%d 只引擎轮询标的不在下载池，将走原生/快照"
                "（示例 %s）", len(outside), outside[:10])

    def coverage_status(self) -> dict:
        """覆盖缺口只读快照（供会话详情/工作台展示）。"""
        with self._coverage_lock:
            return dict(self._coverage)

    def route_status(self) -> dict:
        """实际生效层级累计计数：store（自有库）/ inner（原生或快照）。"""
        with self._coverage_lock:
            return dict(self._routes)

    def local_file_status(self) -> Optional[dict]:
        """本地 ``.lc1`` 新鲜度（只 stat 不解析）；取不到下载池则返回 None。

        末级源是否有当日数据完全取决于外部「数据下载工具」是否在跑；这里给
        会话详情/工作台一个「文件多久没写入」的信号，与 ``minute_health``
        （按标签前进判停滞）互补：前者看第三方有没有在写，后者看我们读到的
        数据有没有在前进。
        """
        provider = self._pool_codes_provider
        if provider is None:
            return None
        try:
            codes = list(provider() or [])
        except Exception:  # noqa: BLE001 — 池读取失败不影响观测
            return None
        if not codes:
            return None
        try:
            from core.engine.live.native_minute import local_minute_file_status

            return local_minute_file_status(codes, now=self._clock())
        except Exception:  # noqa: BLE001
            return None

    def status(self) -> dict:
        """优先读层运行态：健康沿用 inner + 覆盖缺口 + 生效层级计数。"""
        health = (self.minute_health.status()
                  if hasattr(self.minute_health, "status") else None)
        if isinstance(health, dict):
            health = dict(health)
            local = self.local_file_status()
            if local is not None:
                health["local_files"] = local
        return {
            "store": str(self._store.path),
            "frontier_max_lag": self.frontier_max_lag,
            "health": health,
            "coverage": self.coverage_status(),
            "routes": self.route_status(),
            "freshness": self.store_state(),
        }


__all__ = ["StoreFirstMinuteDispatcher"]
