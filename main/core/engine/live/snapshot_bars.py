"""快照合成 1m bar——实盘盘中数据源（TQ 分钟 K 线盘中不可得的补偿）。

实测（2026-11-03 盘中）+ 手册 refresh_kline 说明：TQ 盘中 ``get_market_data``
的 1m/5m 分钟线只到上一交易日（``refresh_cache(force=True)`` 亦无效），
而 ``get_market_snapshot_batch`` 快照实时、``get_market_data`` 1d 含当日实时
日线。→ 盘中 bar 流改由快照按分钟聚合合成，BarPoller 完成判定零改动复用
（``SnapshotQuoteDispatcher`` 与 ``query_quotes_batch`` 同构）。

节拍与线程：引擎 ``_tick_deals``（5s，独立 deals 线程池）每轮 ``sample()``
一次采样；60s 主循环 ``poll()`` 经适配器取已完成 bar 触发。内部状态由
``threading.Lock`` 保护（两池真并发）。

OHLCV 语义：
- stime = 分钟结束时刻（与 TDX 1m K 线一致：10:50 分钟 → 10:51:00）；
- open/close = 分钟内首/末采样 Now，high/low = 采样极值（5s 节拍下
  close 偏差 ≤ 采样间隔，极值可能漏掉采样间尖峰——1m 级信号/风控可接受）；
- volume = 快照当日总量差分（Volume 为日累计口径，单位=手），回退异常 clamp 为 0；
  对外输出（1m 与聚合）统一 ×100 转「股」，与 TQ K 线/回测同量纲；
- 无成交分钟仍产 bar（volume=0、价格持平）——保持 bar 连续性，风控不漏判；
  但**连续 ≥6 根**「同价且量不前进」判为快照源冻结（实测 2026-11-25 002745：
  09:32–09:38 快照价 8.73/量 0，同期库内在 8.75–8.80 正常成交），整段丢弃、
  不推进新鲜度、出 ``snapshot_frozen`` 事件——假 bar 不得进入判定。
- 未达整段丢弃门槛的平价根仍会输出，但带**可证陈旧标记**：``flat``（OHLC 全等
  且 volume=0）+ ``stale_seconds``（该状态相对「上一次价量变化」已持续多少秒）。
  消费端（盘中风控 / 14:50 判定价）按阈值跳过可证陈旧的价，绝不把冻结价当有效价；
  详见 ``provable_stale_seconds`` 与 ``STALE_PRICE_MAX_AGE_SECONDS``。

时段门控：仅 A 股连续竞价时段（09:30-11:30 / 13:00-15:00，Asia/Shanghai，
周末硬规则）采样合成；午休/集合竞价不产假 bar。门控关闭时 ``sample()``
仍执行分钟滚动（跨午休/隔日补完成上一根 forming bar）。

时间语义：全模块 naive datetime，按 Asia/Shanghai 处理（与引擎其余部分一致）。
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, time, timedelta
from typing import Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_AM_OPEN = time(9, 30)
_AM_CLOSE = time(11, 30)
_PM_OPEN = time(13, 0)
_PM_CLOSE = time(15, 0)

# 每 code 保留的已完成 1m bar 上限。1h 聚合需要连续 60 根，取 130 留两个完整
# 1h 桶余量（count 窗口仍由调用方截断，1m 取数行为不变；每会话内存约
# code 数 × 130 个小 dict，量级可忽略）。
_MAX_COMPLETED_BARS = 130

#: 快照源冻结判定阈值：连续这么多根「OHLC 全等且 volume=0」即判冻结。
#: 6 分钟无任何成交且价格一分不动，对 A 股（含极低流动性票）已远超正常静默；
#: 阈值过小会把手数极低的真实静默分钟误判成冻结并制造人工缺口。
FREEZE_MIN_BARS = 6

#: 「可证陈旧」默认阈值（秒，2026-12-25）：bar 已是「平价且成交量不前进」且该
#: 状态持续超过本阈值 → 该 bar 的价格**不得**作为风控判定价/14:50 判定价。
#: 120s = 2 个 1m 根，保守值：单根平价（1 分钟）远未达阈值，只有持续静默/源冻结
#: 才命中，不会因为一点波动就跳过判定。可由 ``live.risk_stale_price`` 覆盖。
STALE_PRICE_MAX_AGE_SECONDS = 120.0

#: 需要用快照合成 1m 聚合的周期 → 每个周期内含的 1m 根数。
#: 键与实盘周期口径一致（``1h``，不是回测的 ``60m``）。
AGGREGATED_PERIOD_MINUTES = {"5m": 5, "15m": 15, "30m": 30, "1h": 60}

FetchSnapshot = Callable[[List[str]], dict]
SessionGate = Callable[[datetime], bool]


def provable_stale_seconds(bar: dict) -> Optional[float]:
    """bar 的「可证陈旧」秒数；无标记或无法证明 → None。

    只有快照合成器产出的 bar 会带 ``flat`` + ``stale_seconds``（平价且成交量
    不前进已持续多少秒）。TQ 原生/自有库 bar 无此标记 → None（消费端一律按
    旧行为处理，绝不因缺标记而跳过判定）。
    """
    if not isinstance(bar, dict) or not bar.get("flat"):
        return None
    try:
        age = float(bar.get("stale_seconds"))
    except (TypeError, ValueError):
        return None
    return age if age >= 0 else None


def default_in_session(now: datetime) -> bool:
    """A 股连续竞价时段判定（周末硬规则；节假日 fail-open 同 TradingCalendar）。"""
    if now.weekday() >= 5:
        return False
    t = now.time()
    return (_AM_OPEN <= t < _AM_CLOSE) or (_PM_OPEN <= t < _PM_CLOSE)


def _minute_end(now: datetime) -> datetime:
    """采样时刻所属分钟的结束时刻（bar stime 语义）。"""
    return now.replace(second=0, microsecond=0) + timedelta(minutes=1)


def _f(v) -> Optional[float]:
    """快照字段（str/num）→ float；非法 → None。"""
    if v is None:
        return None
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def _to_bar_dict(b: dict) -> dict:
    """内部 1m bar → 对外 bar dict（volume 出口统一为「股」）。

    快照 Volume 单位是手（实测：同一交易日快照累计量 = TQ 日线量 / 100），
    内部差分仍按快照原始单位累计；对外输出乘 100 转股，保证合成 bar 与
    TQ K 线、回测的 volume 同量纲（闸门/公式/聚合下游无需再换算）。

    另带「可证陈旧」标记（2026-12-25）：``flat`` = 该根 OHLC 全等且 volume=0；
    ``stale_seconds`` = 平价且量不前进已持续的秒数（无基线可判 → None）。
    风控/14:50 判定价据此跳过冻结价，见 ``STALE_PRICE_MAX_AGE_SECONDS``。
    """
    return {
        "stime": b["label"].strftime("%Y%m%d%H%M%S"),
        "open": b["open"],
        "high": b["high"],
        "low": b["low"],
        "close": b["close"],
        "volume": int(b["volume"]) * 100,
        "flat": bool(b.get("flat")),
        "stale_seconds": b.get("stale_seconds"),
    }


def _bucket_end(label: datetime, minutes: int) -> Optional[datetime]:
    """1m bar（label=分钟终点）所属 ``minutes`` 分钟桶的终点；跨时段/非法 → None。

    桶按**交易时段对齐**（与 TDX 原生分钟线一致）：上午从 09:30、下午从 13:00
    起算，5m→09:35…11:30 / 13:05…15:00；30m→10:00/10:30/11:00/11:30…；
    1h→10:30/11:30/14:00/15:00。桶终点超出收盘 → None（不产出跨界桶）。
    """
    start = label - timedelta(minutes=1)
    t = start.time()
    if _AM_OPEN <= t < _AM_CLOSE:
        session_open, session_close = _AM_OPEN, _AM_CLOSE
    elif _PM_OPEN <= t < _PM_CLOSE:
        session_open, session_close = _PM_OPEN, _PM_CLOSE
    else:
        return None
    anchor = start.replace(
        hour=session_open.hour, minute=session_open.minute, second=0, microsecond=0)
    offset = int((start - anchor).total_seconds() // 60)
    if offset < 0:
        return None
    end = anchor + timedelta(minutes=(offset // minutes + 1) * minutes)
    close_at = start.replace(
        hour=session_close.hour, minute=session_close.minute, second=0, microsecond=0)
    return end if end <= close_at else None


def _aggregate_completed(
    bars: List[dict], minutes: int, period: str, count: int,
) -> List[dict]:
    """已完成 1m bar → ``minutes`` 分钟聚合 bar（只输出**完整桶**）。

    完整性判据：桶内 1m bar 数量 == ``minutes``，且标签从「桶起点+1min」到桶终点
    逐分钟连续。缺任何一分钟（采样停摆/取数失败/开盘中途启动）整桶丢弃——绝不
    用残缺数据冒充周期 bar（与新鲜度闸 fail-safe 同口径）。

    OHLCV：open=首根 open、close=末根 close、high/low=极值、volume=累加后 ×100 转股
    （内部 1m 量是快照原始单位「手」，出口与 ``_to_bar_dict`` 一致统一为股）。
    输出带 ``source=aggregated_1m`` / ``period`` 标记，便于事后区分「聚合」与
    「TQ 原生」。``flat`` / ``stale_seconds`` 取自桶内**最后一根** 1m bar（价量
    动过则延续其「最后一次变化」基线，语义与 1m 出口一致，见 ``_to_bar_dict``）。
    """
    buckets: Dict[datetime, List[dict]] = {}
    for b in bars:
        end = _bucket_end(b["label"], minutes)
        if end is None:
            continue
        buckets.setdefault(end, []).append(b)
    out: List[dict] = []
    for end in sorted(buckets):
        group = sorted(buckets[end], key=lambda x: x["label"])
        if len(group) != minutes:
            continue
        first = end - timedelta(minutes=minutes)
        expected = [first + timedelta(minutes=i + 1) for i in range(minutes)]
        if [g["label"] for g in group] != expected:
            continue
        last = group[-1]
        out.append({
            "stime": end.strftime("%Y%m%d%H%M%S"),
            "open": group[0]["open"],
            "high": max(g["high"] for g in group),
            "low": min(g["low"] for g in group),
            "close": last["close"],
            "volume": int(sum(int(g.get("volume") or 0) for g in group)) * 100,
            "source": "aggregated_1m",
            "period": period,
            "flat": bool(last.get("flat")),
            "stale_seconds": last.get("stale_seconds"),
        })
    return out[-int(count or 10):]


class SnapshotBarSynthesizer:
    """实时快照 → 1m bar 合成器。

    Usage:
        synth = SnapshotBarSynthesizer(codes, fetch_snapshot=TQData().get_market_snapshot_batch 包装)
        # deals 循环每 5s：synth.sample(now)
        # 主循环 BarPoller 经 SnapshotQuoteDispatcher 读 completed_bars
    """

    def __init__(
        self,
        codes: List[str],
        fetch_snapshot: FetchSnapshot,
        in_session: SessionGate = default_in_session,
        freeze_min_bars: int = FREEZE_MIN_BARS,
    ):
        self._codes = list(codes)
        self._fetch = fetch_snapshot
        self._in_session = in_session
        self.freeze_min_bars = max(int(freeze_min_bars or 0), 2)
        # 冻结事件回调（引擎注入）：payload 见 _freeze_unlocked。
        self.on_frozen: Callable[[dict], None] = lambda payload: None
        # 「分钟完成」批量回调（旁路装配，如快照 bar 保守落库）：参数为
        # ``({code: [bar, ...]}, 完成时刻)``，bar 为对外口径（volume 已转股）。
        # 默认空操作 → 未装配时行为与旧版完全一致。
        self.on_bars_completed: Callable[[Dict[str, List[dict]], datetime], None] = (
            lambda bars, now: None)
        # 丢弃回调（仅冻结根）：payload 与 on_frozen 同构，供旁路做冻结计数审计。
        self.on_bars_dropped: Callable[[dict], None] = lambda payload: None
        self._lock = threading.Lock()
        self._reset_all_unlocked()

    # --- 公开接口 ---

    def sample(self, now: datetime) -> None:
        """采样一轮：先滚动完成到期 forming bar（无论门控），门控开放时
        拉快照并入 forming。快照拉取失败仅告警跳过，不破坏既有状态。

        本轮新完成的 bar 在**锁外**交 ``on_bars_completed``（落库等旁路可能
        慢，不能占着采样锁）；早退（非交易时段/拉取失败）同样交付。
        """
        newly: Dict[str, List[dict]] = {}
        try:
            with self._lock:
                newly = self._rollover_unlocked(now)
                if not self._in_session(now):
                    return
                try:
                    snaps = self._fetch(self._codes) or {}
                except Exception as e:  # noqa: BLE001
                    logger.warning("快照拉取失败，跳过本采样：%s", e)
                    return
                # 跨日：重置差分基线与 forming（已完成 bar 保留——BarPoller
                # 基线跨日连续，次日不回放昨日 bar）。「最后一次价量变化」基线
                # 同样重置：否则次日首根平价 bar 会按隔夜时长判成可证陈旧。
                if self._last_date is not None and now.date() != self._last_date:
                    self._forming = {c: None for c in self._codes}
                    self._last_volume = {c: None for c in self._codes}
                    self._last_change = {c: None for c in self._codes}
                    logger.info("快照合成跨交易日重置差分基线（%s → %s）",
                                self._last_date, now.date())
                self._last_date = now.date()
                for code in self._codes:
                    # 单只股票的字段异常不得打断整轮采样（否则后续 code 本分钟全部丢失）
                    try:
                        snap = snaps.get(code)
                        if not isinstance(snap, dict):
                            continue
                        price = _f(snap.get("Now"))
                        vol = _f(snap.get("Volume"))
                        if price is None or price <= 0:
                            continue
                        last_vol = self._last_volume.get(code)
                        # Volume 由数值变 None（快照字段缺失）：本分钟量 clamp 到 0，
                        # 并保留原差分基线（下次有量时把缺口累计回来），避免
                        # int(None - last) 抛 TypeError 中断整轮采样。
                        if vol is None or last_vol is None:
                            delta = 0
                        else:
                            delta = max(0, int(vol - last_vol))
                        if vol is not None:
                            self._last_volume[code] = vol
                        self._update_forming_unlocked(code, now, price, delta)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("快照合成跳过 %s：%s", code, e)
        finally:
            if newly:
                self._emit_completed(newly, now)

    def completed_bars(
        self, codes: Optional[List[str]] = None, count: int = 10,
    ) -> Dict[str, List[dict]]:
        """已完成（分钟已结束）的合成 bar，{code: [bar, ...]}，与
        ``query_quotes_batch`` 返回同构；bar 按时间升序，取末 ``count`` 根。"""
        want = list(codes) if codes else list(self._codes)
        with self._lock:
            out: Dict[str, List[dict]] = {}
            for code in want:
                bars = self._completed.get(code, [])[-int(count or 10):]
                out[code] = [_to_bar_dict(b) for b in bars]
            return out

    def aggregated_bars(
        self, codes: Optional[List[str]] = None, period: str = "5m",
        count: int = 10,
    ) -> Dict[str, List[dict]]:
        """已完成 1m bar → 5m/15m/30m/1h 聚合 bar（TQ 原生分钟线过期时的兜底）。

        数据全部来自本进程内存（``_completed``），不触 TQ；只输出完整桶
        （见 ``_aggregate_completed``）。返回与 ``query_quotes_batch`` 同构：
        ``{code: [bar, ...]}`` 升序，取末 ``count`` 根；不支持的周期返回空。
        聚合 bar 带 ``source=aggregated_1m``，供调用方在事件/日志中标注来源。
        """
        key = str(period or "")
        minutes = AGGREGATED_PERIOD_MINUTES.get(key)
        if not minutes:
            return {}
        want = list(codes) if codes else list(self._codes)
        n = max(int(count or 10), 1)
        with self._lock:
            return {
                code: _aggregate_completed(
                    self._completed.get(code) or [], minutes, key, n)
                for code in want
            }

    def latest_price(self, code: str) -> Optional[Tuple[float, datetime]]:
        """最近一次快照采样：(价格, 采样所属分钟终点)；无样本 → None。

        forming（本分钟最新样本）优先，回退最近一根已完成 bar 的 close。
        与 ``completed_bars`` 的区别：这里是**采样价**而非闭合 bar，供提交前
        价格刷新这类「只要盘口最新价」的场景使用——TQ 本地 1m 盘中只到上一
        交易日（见模块 docstring），不能用它冒充当日实时价。
        """
        c = str(code or "").strip()
        if not c:
            return None
        with self._lock:
            f = self._forming.get(c)
            if f is not None:
                return float(f["close"]), f["label"]
            bars = self._completed.get(c) or []
            if bars:
                return float(bars[-1]["close"]), bars[-1]["label"]
        return None

    def open_at(self, codes: Optional[List[str]], start: datetime) -> Dict[str, float]:
        """指定分钟区间（``start`` 起、1 分钟）的开盘价，``{code: open}``。

        bar 标签 = 分钟终点（``start + 1min``）。同时查 forming 与 completed：
        该分钟刚开始时首个采样即建 forming（open 一经建立不再变化），
        ``start+1min`` 时刻起由 ``_rollover_unlocked`` 移入 completed。
        取不到的 code 不返回（调用方 fail-closed，绝不伪造价格）。
        """
        label = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
        want = list(codes) if codes else list(self._codes)
        out: Dict[str, float] = {}
        with self._lock:
            for code in want:
                f = self._forming.get(code)
                if f is not None and f["label"] == label:
                    out[code] = f["open"]
                    continue
                for b in reversed(self._completed.get(code, [])):
                    if b["label"] == label:
                        out[code] = b["open"]
                        break
                    if b["label"] < label:
                        break
        return out

    def add_codes(self, codes: List[str]) -> None:
        """动态扩池（账户对齐：外部持仓导入后纳入快照合成/风控驱动）。

        新代码从零起算（无历史回放）：首个采样建基线，其后正常聚合。
        已存在的代码忽略。"""
        with self._lock:
            for code in codes:
                c = str(code or "").strip()
                if not c or c in self._codes:
                    continue
                self._codes.append(c)
                self._completed[c] = []
                self._forming[c] = None
                self._last_volume[c] = None
                self._last_change[c] = None

    def reset(self) -> None:
        """清空全部状态（E8 离线恢复 / 会话重开时与 poller.reset_baseline 对齐）。"""
        with self._lock:
            self._reset_all_unlocked()

    # --- 内部 ---

    def _reset_all_unlocked(self) -> None:
        self._completed: Dict[str, List[dict]] = {c: [] for c in self._codes}
        self._forming: Dict[str, Optional[dict]] = {c: None for c in self._codes}
        self._last_volume: Dict[str, Optional[float]] = {c: None for c in self._codes}
        self._last_date: Optional[date] = None
        # 「最后一次价量变化」的 1m bar 标签（每 code）：平价且量不前进的根据此
        # 算出已静默多久（写入 bar 的 ``stale_seconds``，供风控/判定价判陈旧）。
        # None = 本日尚无基线（首根平价 bar 只立基线、不判陈旧）。
        self._last_change: Dict[str, Optional[datetime]] = {
            c: None for c in self._codes}
        # 最近一根「已闭合」1m bar 的分钟终点（跨 code 取最大）。watchdog 用它
        # 作为行情新鲜度基准：采样/快照拉取一旦停摆，该值不再推进。
        self._last_completed_at: Optional[datetime] = None
        # 冻结检测状态：当前连续「同价零量」根 / 已判冻结的 code（喂数恢复前
        # 后续平价零量根一律丢弃）。
        self._flat_run: Dict[str, List[dict]] = {}
        self._frozen: set = set()

    @property
    def last_completed_at(self) -> Optional[datetime]:
        """最近一根已闭合 1m bar 的分钟终点（Asia/Shanghai naive）。"""
        with self._lock:
            return self._last_completed_at

    def _rollover_unlocked(self, now: datetime) -> Dict[str, List[dict]]:
        """forming bar 的分钟已结束 → 移入 completed（门控无关，跨午休/隔日补完成）。

        冻结根（连续 ≥``freeze_min_bars`` 根同价零量）不进 ``_completed``、不推进
        ``_last_completed_at``：既不得进入判定，也不能让 watchdog 把冻结当新鲜。

        返回本轮**实际进入** ``_completed`` 的 bar（``{code: [bar, ...]}``），
        供 :meth:`_emit_completed` 在锁外交给旁路消费。
        """
        completed: Dict[str, List[dict]] = {}
        for code in self._codes:
            f = self._forming.get(code)
            if f is None or f["label"] > now:
                continue
            self._forming[code] = None
            if self._freeze_check_unlocked(code, f):
                continue
            self._mark_staleness_unlocked(code, f)
            lst = self._completed.setdefault(code, [])
            lst.append(f)
            if len(lst) > _MAX_COMPLETED_BARS:
                del lst[:len(lst) - _MAX_COMPLETED_BARS]
            self._last_completed_at = f["label"]
            completed.setdefault(code, []).append(f)
        return completed

    def _emit_completed(self, newly: Dict[str, List[dict]],
                        now: datetime) -> None:
        """把本轮完成的 bar 交 ``on_bars_completed``（对外口径，volume=股）。

        旁路（如快照落库）异常只告警，绝不影响采样与判定链路。
        """
        fn = self.on_bars_completed
        if fn is None:
            return
        payload = {code: [_to_bar_dict(b) for b in bars]
                   for code, bars in newly.items() if bars}
        if not payload:
            return
        try:
            fn(payload, now)
        except Exception:  # noqa: BLE001
            logger.warning("快照完成回调失败（不影响采样）", exc_info=True)

    def _mark_staleness_unlocked(self, code: str, bar: dict) -> None:
        """给已完成 bar 打「可证陈旧」标记（就地写 ``flat`` / ``stale_seconds``）。

        判据：OHLC 四价全等且 volume=0（本分钟既无价变也无成交）。命中时按
        「上次价量变化」基线算持续秒数写入 ``stale_seconds``；非平价的根刷新
        基线、``stale_seconds=None``。基线缺失（本日首根）只立基线不判陈旧——
        绝不因「还没观测到变化」就断言陈旧。
        """
        flat = (int(bar.get("volume") or 0) == 0
                and bar["open"] == bar["high"] == bar["low"] == bar["close"])
        bar["flat"] = flat
        if not flat:
            self._last_change[code] = bar["label"]
            bar["stale_seconds"] = None
            return
        baseline = self._last_change.get(code)
        if baseline is None:
            self._last_change[code] = bar["label"]
            bar["stale_seconds"] = None
            return
        bar["stale_seconds"] = max(
            0.0, (bar["label"] - baseline).total_seconds())

    def _freeze_check_unlocked(self, code: str, bar: dict) -> bool:
        """判断并处理快照源冻结；返回 True 表示该根必须丢弃。

        判据（第二信号 = 快照累计量连续差分恒为 0）：OHLC 四价全等且 volume=0
        连续 ``freeze_min_bars`` 根 → 冻结。已判冻结的 code 在喂数恢复（出现任一
        非平价根或有量根）前，后续平价零量根继续丢弃。
        """
        flat = (int(bar.get("volume") or 0) == 0
                and bar["open"] == bar["high"] == bar["low"] == bar["close"])
        if not flat:
            self._flat_run.pop(code, None)
            self._frozen.discard(code)
            return False
        if code in self._frozen:
            return True
        run = self._flat_run.setdefault(code, [])
        run.append(bar)
        if len(run) < self.freeze_min_bars:
            return False
        self._frozen.add(code)
        self._flat_run.pop(code, None)
        self._purge_unlocked(code, run)
        self._freeze_unlocked(code, run)
        return True

    def _purge_unlocked(self, code: str, run: List[dict]) -> None:
        """把本轮冻结根中已进入 ``_completed`` 的前几根摘掉（按对象身份）。

        若 ``_last_completed_at`` 正落在被摘掉的根上，回退到剩余根的跨 code
        最大值——否则冻结期间 watchdog 仍把「假新鲜」当健康。
        """
        dropped = {id(b) for b in run}
        lst = self._completed.get(code) or []
        kept = [b for b in lst if id(b) not in dropped]
        if len(kept) == len(lst):
            return
        self._completed[code] = kept
        if (self._last_completed_at is not None
                and any(b["label"] == self._last_completed_at for b in run)):
            labels = [b[-1]["label"] for b in self._completed.values() if b]
            self._last_completed_at = max(labels) if labels else None

    def _freeze_unlocked(self, code: str, run: List[dict]) -> None:
        """投递冻结事件：票数/根数/时间范围 + 逐根标签（回放据此扣判定次数）。"""
        labels = [b["label"] for b in run]
        payload = {
            "gate": "snapshot_frozen",
            "code": code,
            "codes": 1,
            "bars": len(labels),
            "window": [labels[0].strftime("%H:%M"), labels[-1].strftime("%H:%M")],
            "labels": [t.strftime("%H:%M") for t in labels],
            "freeze_min_bars": self.freeze_min_bars,
            "at": labels[-1].strftime("%Y-%m-%d %H:%M:%S"),
        }
        logger.warning(
            "快照源疑似冻结，丢弃 %d 根（%s %s–%s）：同价 %.2f 且量不前进",
            len(labels), code, payload["window"][0], payload["window"][1],
            float(run[-1]["close"]))
        try:
            self.on_frozen(payload)
        except Exception:
            logger.warning("快照冻结事件投递失败", exc_info=True)
        try:
            self.on_bars_dropped(payload)
        except Exception:
            logger.warning("快照丢弃回调投递失败", exc_info=True)

    def _update_forming_unlocked(
        self, code: str, now: datetime, price: float, delta: int,
    ) -> None:
        label = _minute_end(now)
        f = self._forming.get(code)
        if f is None or f["label"] != label:
            self._forming[code] = {
                "label": label, "open": price, "high": price,
                "low": price, "close": price, "volume": delta,
            }
            return
        f["high"] = max(f["high"], price)
        f["low"] = min(f["low"], price)
        f["close"] = price
        f["volume"] += delta


class SnapshotQuoteDispatcher:
    """BarPoller 行情适配器：把合成器已完成 bar 以 ``query_quotes_batch``
    同构格式暴露（``supports_batch_quote=True``）。1m 返回原生合成 bar；
    5m/15m/30m/1h 返回由 1m 聚合的 bar（``source=aggregated_1m``）；其余
    周期返回空 → BarPoller 视为无数据，与桥离线路径一致。"""

    supports_batch_quote = True
    #: 本适配器返回的每一根都已是闭合 bar：``completed_bars`` 只吐
    #: ``_rollover_unlocked`` 移入 ``_completed`` 的 bar，而该迁移的判定条件是
    #: 采样时刻 ``now >= f["label"]``（label = 分钟区间终点）。forming bar 永不
    #: 出现在返回窗口 → BarPoller 无需再「等下一根」把最新一根当进行中。
    bars_explicitly_completed = True

    def __init__(self, synthesizer: SnapshotBarSynthesizer):
        self._synth = synthesizer

    @property
    def synthesizer(self) -> SnapshotBarSynthesizer:
        """底层合成器（MarketDataService 自动发现聚合兜底能力用）。"""
        return self._synth

    def query_quotes_batch(
        self, codes, period: str = "1m", count: int = 10,
    ) -> Dict[str, list]:
        key = str(period)
        want = [str(c) for c in (codes or [])]
        n = max(int(count or 10), 2)
        if key == "1m":
            return self._synth.completed_bars(want, count=n)
        if key in AGGREGATED_PERIOD_MINUTES:
            return self._synth.aggregated_bars(want, period=key, count=n)
        return {}

    def query_quote(self, code: str, period: str = "1m", count: int = 10) -> list:
        return self.query_quotes_batch([code], period, count).get(str(code), [])
