"""原生分钟数据源（实盘盘中 1m/5m/…）— 可选开关 ``live.native_minute.enabled``。

背景（2026-11-20 实测）：盘中 1m/5m 本地原生文件（``.lc1``/``.lc5``）由外部
「数据下载工具」15–30 秒一轮写入，TQ ``get_market_data`` 直接读到的就是盘中
最新数据；此前实盘 1m 走快照合成，与回测（原生 K 线）口径不同。

默认关闭（沿用快照合成，行为与接入前一致）。开启后：

- 1m 读原生 ``.lc1``、5m 读原生 ``.lc5``，15m/30m/1h 走原生周期（TDX 由
  ``.lc1`` 聚合），与回测同源，不走快照合成；
- **只保留标签时间 <= 当前墙钟的已闭合 bar**（标签=区间终点）；最后一根
  正在形成的桶丢弃，不进入信号与风控；
- **1m 不得用昨日数据冒充当日**：``.lc1`` 由外部下载工具补齐，工具忘开时
  文件里只有昨日收盘及以前的数据。1m 读取一律丢弃「标签日期 != 今日」的根，
  绝不让昨日 bar 混进当日判定；
- **当日无数据即回落**：交易时段内已过该时段首根标签时刻（09:31 / 13:01）
  仍读不到任何当日 1m 根 → 立即回落快照合成（reason=``no_today_data``），
  不等停滞阈值；文件缺失/读取异常同样静默降级，不向调用方抛错；
- **逐票新鲜度**：源级健康只看「最快的那只」，同批里某票落后超过停滞阈值
  （实测 600000 盘中落后 18 分钟、其余票新鲜）→ 该票本轮按无数据处理，
  不得用陈旧根冒充当日最新；
- **判新只看 bar 标签前进**，不看 mtime（下载工具对无变化文件会跳过写盘）；
- 交易时段内超过 ``stall_timeout_seconds`` 未前进（工具中途被关/清单未更新）
  → 自动回落快照合成，WARNING + risk 事件留痕（原因/时刻/滞后）；恢复前进时
  同样留痕并切回原生；
- 午休与非交易时段不判停滞，避免 11:30–13:00 误报。

时间语义：全模块 naive datetime，按 Asia/Shanghai 处理（与引擎其余部分一致）。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from ..bar_poller import parse_bar_time
from .snapshot_bars import default_in_session
from .timing import now_shanghai

logger = logging.getLogger("core.engine.live.native_minute")

#: 原生分钟数据源支持的周期（其余周期不拦，交回调用方/兜底）。
NATIVE_PERIODS = ("1m", "5m", "15m", "30m", "1h")

_AM_OPEN = time(9, 30)
_AM_CLOSE = time(11, 30)
_PM_OPEN = time(13, 0)
#: 各交易时段「首根已闭合 1m 标签」时刻：09:31 / 13:01。到点仍无当日数据
#: 即说明外部下载工具没开（`.lc1` 只剩昨日），必须立即回落快照。
_AM_FIRST_LABEL = time(9, 31)
_PM_FIRST_LABEL = time(13, 1)

#: 停滞判定的最短阈值：外部工具 15–30s 一轮，阈值过小会在正常写入间隙误报。
_MIN_STALL_SECONDS = 60.0

#: 本地分钟文件 mtime 落后超过该自然日数 → 视为「数据下载工具疑似未开启」。
LOCAL_MINUTE_STALE_DAYS = 3


def closed_bars(bars: List[dict], now: datetime) -> List[dict]:
    """只保留标签时间 ``<= now`` 的已闭合 bar（按 stime 升序、同标签去重）。

    标签语义 = 分钟/桶终点：标签大于墙钟说明该桶仍在形成，必须丢弃
    （不得进入信号与风控）。``now`` 为 naive 上海时间。
    """
    seen: Dict[datetime, dict] = {}
    for bar in bars or []:
        bt = parse_bar_time(bar)
        if bt is None or bt > now:
            continue
        seen[bt] = bar
    return [seen[t] for t in sorted(seen)]


def latest_closed_bar(bars: List[dict], now: datetime) -> Optional[dict]:
    """``bars`` 中标签 ``<= now`` 的最新一根；没有闭合 bar → None。"""
    closed = closed_bars(bars, now)
    return closed[-1] if closed else None


def drop_frozen_tail(bars: List[dict], min_run: int = 6) -> List[dict]:
    """截掉尾部「OHLCV 完全相同且成交量 > 0」的连续重复段。

    原生 ``.lc1`` 由外部工具直接写盘，异常时会出现「标签在前进、内容却是同一
    根反复填充」的记录。2026-11-24 实测：601128 自 10:04 起 206 根完全相同
    （6.26 / 546900），600000 全天 239 根相同（10.75 / 2723600）；用 count=12
    读 600000 也返回 24 根、后 12 根全是同一根填充。这类记录不会被停滞判定拦下
    （标签仍在前进），只能在此按内容识别——重复段整体丢弃，交回停滞/回落判定，
    绝不作为真实 bar 进入信号与风控。

    阈值取 6 根：真实成交里连续 6 分钟「四价相同且成交量逐股相同」几乎不可能，
    而实测的填充段都远超 6 根；零成交分钟（volume=0）允许相邻重复（停牌/无成交
    的正常形态），不在此列。
    """
    if not bars:
        return []

    def _key(bar: dict):
        return (bar.get("open"), bar.get("high"), bar.get("low"),
                bar.get("close"), bar.get("volume"))

    tail = _key(bars[-1])
    try:
        tail_volume = float(tail[4] or 0)
    except (TypeError, ValueError):
        tail_volume = 0.0
    if tail_volume <= 0:
        return list(bars)
    start = len(bars) - 1
    while start > 0 and _key(bars[start - 1]) == tail:
        start -= 1
    if len(bars) - start >= max(int(min_run), 2):
        return list(bars[:start])
    return list(bars)


def fetch_native_bars(
    codes: List[str], period: str = "1m", count: int = 10,
) -> Dict[str, List[dict]]:
    """原生 K 线批量取数（TQ 本地文件，前复权，与回测同源）。

    直接复用 ``TdxTqDispatcher`` 的代码规整与 ``raw_to_bars`` 转换，避免
    与主通道的取数口径分叉；异常向上抛，由调用方决定是否触发回落。
    """
    from core.tq.data import TQData

    from ..tdx_tq_dispatcher import normalize_symbol, raw_to_bars

    pairs = []
    seen = set()
    for code in codes or []:
        code6 = re.sub(r"\D", "", str(code or ""))[:6]
        if len(code6) != 6:
            continue
        tq_code = normalize_symbol(code)
        if tq_code in seen:
            continue
        seen.add(tq_code)
        pairs.append((str(code), tq_code))
    if not pairs:
        return {}
    raw = TQData().get_history_raw(
        [tq for _, tq in pairs], [period], dividend_type="none",
        count=max(int(count or 10), 2), priority="P0")
    converted = raw_to_bars(raw, period)
    return {orig: converted.get(tq, []) for orig, tq in pairs}


def _tdx_root(tdx_root=None) -> Optional[str]:
    """通达信安装目录（显式入参 > config.tdx_path > D:\\zd_zyb）。"""
    if tdx_root:
        return str(tdx_root)
    try:
        from core.config import load_config

        cfg = load_config() or {}
        value = str(cfg.get("tdx_path") or "").strip()
        if value:
            return value
    except Exception:  # pragma: no cover - 配置异常回退默认目录
        pass
    return "D:\\zd_zyb"


def _exchange_dir(code6: str) -> Optional[str]:
    """6 位代码 → vipdoc 交易所目录名（sh/sz/bj）。

    口径统一到 ``engine.market_rules.exchange_dir_for_code``：北交所 92xxxx
    此前被「首位 9 → sh」误判，导致 920xxx 的分钟后缀文件永远找不到。
    """
    if not code6:
        return None
    from ..market_rules import exchange_dir_for_code

    return exchange_dir_for_code(code6)


def local_minute_file_status(
    codes: Optional[List[str]] = None,
    *,
    period: str = "1m",
    tdx_root=None,
    max_files: int = 20,
    now: Optional[datetime] = None,
    stale_days: Optional[int] = None,
) -> dict:
    """本地分钟文件（``.lc1``/``.lc5``）的「最后写入时刻」——只 stat，不解析。

    为什么只 stat：``.lc1`` 二进制格式不在本平台解析范围内（统一经 TQ 读取），
    但「文件多久没被写过」足以判断外部「数据下载工具」是否还开着——这是平台
    唯一能在不读文件内容的前提下拿到的第三方新鲜度信号。

    ``codes`` 为空时不做任何 stat（目录下动辄上千个文件，逐个 stat 会拖慢
    会话详情轮询），返回 ``checked=0`` 并说明原因。
    """
    now = now or now_shanghai()
    limit_stale = LOCAL_MINUTE_STALE_DAYS if stale_days is None else int(stale_days)
    root = _tdx_root(tdx_root)
    if not root:
        return {"enabled": False, "reason": "tdx_root_missing"}
    ext = "lc5" if str(period) == "5m" else "lc1"
    wanted: List[str] = []
    seen = set()
    for raw in codes or []:
        code6 = re.sub(r"\D", "", str(raw or ""))[:6]
        if len(code6) != 6 or code6 in seen:
            continue
        seen.add(code6)
        wanted.append(code6)
        if len(wanted) >= max(int(max_files), 1):
            break
    if not wanted:
        return {"enabled": True, "period": str(period), "checked": 0,
                "reason": "no_codes", "stale": None}
    newest_mtime: Optional[float] = None
    newest_code: Optional[str] = None
    checked = 0
    missing = 0
    for code6 in wanted:
        exchange = _exchange_dir(code6)
        if exchange is None:
            continue
        path = (Path(root) / "vipdoc" / exchange / "minline"
                / ("%s%s.%s" % (exchange, code6, ext)))
        try:
            mtime = path.stat().st_mtime
        except OSError:
            missing += 1
            continue
        checked += 1
        if newest_mtime is None or mtime > newest_mtime:
            newest_mtime = mtime
            newest_code = code6
    if newest_mtime is None:
        return {"enabled": True, "period": str(period), "checked": 0,
                "missing": missing, "newest_at": None, "newest_code": None,
                "age_days": None, "age_minutes": None, "stale": None}
    newest_dt = datetime.fromtimestamp(newest_mtime)
    delta = now - newest_dt
    age_minutes = max(int(delta.total_seconds() // 60), 0)
    age_days = max((now.date() - newest_dt.date()).days, 0)
    return {
        "enabled": True,
        "period": str(period),
        "checked": checked,
        "missing": missing,
        "newest_at": newest_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "newest_code": newest_code,
        "age_days": age_days,
        "age_minutes": age_minutes,
        "stale": bool(age_days > limit_stale),
        "stale_days": limit_stale,
    }


class MinuteSourceHealth:
    """原生分钟数据「前进 / 停滞」状态机（回落判据的唯一来源）。

    - 前进判据：本轮观测到的最大已闭合标签 > ``last_label``；
    - 停滞：交易时段内距 ``last_advanced_at`` 超过 ``stall_timeout_seconds``；
    - 回落期间即使标签不变也保持回落，直到标签真正前进才恢复；
    - ``on_transition`` 回调用于 risk 事件留痕（回落/恢复都不能静默）。
    """

    def __init__(
        self,
        stall_timeout_seconds: float = 180.0,
        clock: Callable[[], datetime] = now_shanghai,
        in_session: Callable[[datetime], bool] = default_in_session,
    ) -> None:
        self.stall_timeout_seconds = max(
            float(stall_timeout_seconds or 0), _MIN_STALL_SECONDS)
        self._clock = clock
        self._in_session = in_session
        self.started_at = clock()
        #: 是否真正参与过取数：只有「被选中并执行过 observe」才判停滞。
        #: 未参与（存储/快照全量覆盖）时 last_advanced_at 恒空，若照旧判停滞，
        #: 面板会误报「原生数据已停止前进」（2026-11-26 实盘误报）。
        self.observed_once = False
        self.last_label: Optional[datetime] = None
        self.last_advanced_at: Optional[datetime] = None
        self.in_fallback = False
        self.fallback_since: Optional[datetime] = None
        self.reason = ""
        self.on_transition: Optional[Callable[[dict], None]] = None

    # --- 观测 ---

    def observe(self, labels: List[Optional[datetime]],
                now: Optional[datetime] = None,
                expected_today: bool = False) -> None:
        """上报本轮已闭合 bar 的标签集合；标签前进则刷新前进时刻并尝试恢复。

        ``expected_today=True``（1m 路径）时额外守一条：已过本时段首根标签
        时刻仍**没有任何当日标签** → 外部下载工具没开，立即回落快照，不等
        停滞阈值（否则开盘后 1–3 分钟无数据、判定静默缺失）。
        """
        now = now or self._clock()
        self.observed_once = True
        known = [t for t in (labels or []) if t is not None]
        max_label = max(known) if known else None
        if max_label is not None and (
            self.last_label is None or max_label > self.last_label
        ):
            self.last_label = max_label
            # 以标签时刻作为「最后前进」起算点：会话中途启动时若工具已停，
            # 直接按真实数据时刻判定停滞，不会把启动时刻误当成前进时刻。
            self.last_advanced_at = max_label
            if self.in_fallback:
                self._transition(False, now, "native_recovered")
        if (expected_today and max_label is None and not self.in_fallback
                and self._in_session(now)
                and now.time() >= self._first_label_time(now)):
            self._transition(True, now, "no_today_data")
            return
        self._evaluate(now)

    @staticmethod
    def _first_label_time(now: datetime) -> time:
        """当前交易时段的首根闭合 1m 标签时刻（09:31 / 13:01）。"""
        return _AM_FIRST_LABEL if now.time() < _PM_OPEN else _PM_FIRST_LABEL

    def _evaluate(self, now: datetime) -> None:
        """按墙钟判定停滞；非交易时段（午休/收盘）不判。

        从未参与取数（``observed_once=False``，即取数全由自有存储/快照承担）
        时不判停滞——否则会把「末级兜底未被选用」误报成「数据停止前进」。
        """
        if not self.observed_once:
            return
        if not self._in_session(now) or self.in_fallback:
            return
        ref = self._reference(now)
        if (now - ref).total_seconds() > self.stall_timeout_seconds:
            self._transition(True, now, "no_advance")

    def _session_start(self, now: datetime) -> datetime:
        """当前交易时段起点时刻（09:30 / 13:00）。"""
        start = _AM_OPEN if now.time() < _AM_CLOSE else _PM_OPEN
        return datetime.combine(now.date(), start)

    def _session_anchor(self, now: datetime) -> datetime:
        """本交易时段起点（09:30 / 13:00），但不早于会话启动时刻。"""
        return max(self._session_start(now), self.started_at)

    def _reference(self, now: datetime) -> datetime:
        """停滞/滞后参考点：最后前进时刻；跨时段时以下一时段起点为下限。

        上午最后一根标签（如 11:29；TDX 原生无 11:30 根）在午休后仍会被 13:00
        首轮取回；若直接拿它作参考，会把整段午休算成停滞并误报回落。此时改用
        下午开盘作参考（13:00 只是桶锚点、不是 bar 标签，下午首根为 13:01）。
        同一时段内的判定不变（仍按标签时刻起算，可识别中途停写）。
        """
        ref = self.last_advanced_at or self._session_anchor(now)
        if ref < self._session_start(now):
            return self._session_anchor(now)
        return ref

    def _lag_seconds(self, now: datetime) -> int:
        return max(int((now - self._reference(now)).total_seconds()), 0)

    # --- 状态 ---

    def is_fallback(self, now: Optional[datetime] = None) -> bool:
        """当前是否应回落快照合成（会先按墙钟刷新停滞判定）。"""
        self._evaluate(now or self._clock())
        return self.in_fallback

    def status(self, now: Optional[datetime] = None) -> dict:
        """工作台/会话详情展示用的只读状态（含最后前进时刻与滞后秒数）。

        ``mode=idle``：已启用但从未参与取数（存储/快照已全覆盖），不判停滞。
        """
        now = now or self._clock()
        self._evaluate(now)
        participating = self.observed_once
        never_advanced = self.last_advanced_at is None
        return {
            "enabled": True,
            "mode": ("idle" if not participating
                     else "fallback" if self.in_fallback else "native"),
            "participating": participating,
            "last_advance_at": (
                self.last_advanced_at.strftime("%Y-%m-%d %H:%M:%S")
                if self.last_advanced_at is not None else None),
            "last_label": (
                self.last_label.strftime("%Y-%m-%d %H:%M")
                if self.last_label is not None else None),
            # 从未前进时不给「滞后秒数」：此时参考点是本时段起点（09:30/13:00），
            # 把它当作「已滞后 N 秒」会夸大成整段时间的数据中断（2026-12-01）。
            "lag_seconds": (0 if not participating
                            else None if never_advanced
                            else self._lag_seconds(now)),
            "no_today_data": bool(participating and never_advanced),
            "stalled": self.in_fallback,
            "reason": self.reason,
            "stall_timeout_seconds": int(self.stall_timeout_seconds),
        }

    # --- 回落 / 恢复留痕 ---

    def _transition(self, to_fallback: bool, now: datetime, reason: str) -> None:
        self.in_fallback = to_fallback
        self.reason = reason
        self.fallback_since = now if to_fallback else None
        lag = self._lag_seconds(now)
        last_at = (
            self.last_advanced_at.strftime("%H:%M:%S")
            if self.last_advanced_at is not None else "从未前进")
        if to_fallback:
            if self.last_advanced_at is None:
                # 从未前进：没有「上次前进」可对比，不报滞后秒数（否则会把
                # 本时段起点到现在的整段算成数据中断），只说本轮已跳过。
                message = (
                    "末级本地分钟源本时段无当日数据，跳过本轮"
                    "（自有库/快照不受影响）")
            else:
                message = (
                    "原生分钟数据停止前进（最后前进 %s，已滞后 %d 秒），"
                    "跳过末级本地源（自有库/快照不受影响）" % (last_at, lag))
            logger.warning("%s（reason=%s, at=%s）", message, reason, now)
        else:
            message = (
                "原生分钟数据恢复前进（最后标签 %s），切回原生取数"
                % (self.last_label.strftime("%H:%M") if self.last_label else "—"))
            logger.info("%s（at=%s）", message, now)
        payload = {
            "gate": "native_minute",
            "rule": "fallback" if to_fallback else "recovered",
            "message": message,
            "reason": reason,
            "last_advance_at": (
                self.last_advanced_at.strftime("%Y-%m-%d %H:%M:%S")
                if self.last_advanced_at is not None else None),
            "lag_seconds": (
                None if self.last_advanced_at is None else lag),
            "at": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if self.on_transition is None:
            return
        try:
            self.on_transition(payload)
        except Exception:  # noqa: BLE001 — 留痕失败不影响行情主链路
            logger.warning("原生分钟状态事件投递失败", exc_info=True)


class NativeMinuteDispatcher:
    """BarPoller 行情适配器：读原生分钟文件，停滞时回落快照合成。

    与 ``SnapshotQuoteDispatcher`` 同构（``query_quotes_batch`` /
    ``query_quote``）。``bars_explicitly_completed=True``：返回窗口内只含
    ``label <= now`` 的闭合 bar，BarPoller 无需再等下一根确认。

    ``minute_health`` 供 ``MarketDataService`` 做周期派发决策（回落期间
    强制走快照聚合），也供会话详情接口暴露给工作台。
    """

    supports_batch_quote = True
    bars_explicitly_completed = True

    def __init__(
        self,
        health: MinuteSourceHealth,
        fallback=None,
        fetch_batch: Optional[Callable[..., Dict[str, List[dict]]]] = None,
        clock: Callable[[], datetime] = now_shanghai,
    ) -> None:
        self.minute_health = health
        self._fallback = fallback
        self._fetch_batch = fetch_batch or fetch_native_bars
        self._clock = clock
        # 取数异常（文件缺失/工具未开）只 WARNING 一次，避免每轮刷 traceback。
        self._fetch_error_logged = False

    @staticmethod
    def _today_only(bars: List[dict], now: datetime) -> List[dict]:
        """只保留标签日期 == 今日的 1m 根（昨日数据不得冒充当日）。"""
        out: List[dict] = []
        for bar in bars or []:
            label = parse_bar_time(bar)
            if label is not None and label.date() == now.date():
                out.append(bar)
        return out

    def query_quotes_batch(
        self, codes, period: str = "1m", count: int = 10,
    ) -> Dict[str, list]:
        key = str(period)
        want = [str(c) for c in (codes or [])]
        n = max(int(count or 10), 2)
        if key not in NATIVE_PERIODS:
            return self._fallback_batch(want, key, n)
        now = self._clock()
        # 回落期间仍每轮尝试原生取数：只有真正读到更大的标签才能恢复；
        # 返回数据仍用快照合成（回落不静默、也不因一次空拉就永久放弃原生）。
        # 1m 多取 2 根：剔除未完成桶后仍能凑满 count
        fetch_n = n + 2 if key == "1m" else n
        try:
            raw = self._fetch_batch(want, key, fetch_n)
            self._fetch_error_logged = False
        except Exception:  # noqa: BLE001 — 单轮失败不切换，等停滞阈值判定
            if not self._fetch_error_logged:
                logger.warning(
                    "原生分钟取数失败 period=%s（文件缺失或外部下载工具未开，"
                    "按无当日数据降级快照；后续轮次不再刷该告警）", key)
                self._fetch_error_logged = True
            else:
                logger.debug("原生分钟取数仍失败 period=%s", key)
            raw = {}
        if key == "1m":
            # 工具忘开时文件里只剩昨日及更早的数据：一律丢弃跨日根，
            # 让健康态按「当日无数据」立即回落快照，绝不用昨日冒充当日。
            raw = {code: self._today_only(raw.get(code) or [], now)
                   for code in want}
        out = {
            code: closed_bars(drop_frozen_tail(raw.get(code) or []), now)[-n:]
            for code in want
        }
        labels = [
            parse_bar_time(bar) for bars in out.values() for bar in bars
        ]
        self.minute_health.observe(labels, now, expected_today=(key == "1m"))
        if self.minute_health.is_fallback(now):
            return self._fallback_batch(want, key, n)
        if key == "1m":
            # 逐票新鲜度（源级健康只反映「最快的那只」）：同批里某票落后超过
            # 停滞阈值（如 600000 落后 18 分钟，其余票新鲜）→ 该票本轮按无数据
            # 处理，交给快照/空，绝不用陈旧根冒充当日最新。午休/盘后不要求新鲜。
            out = self._drop_stale_codes(out, now)
        return out

    def _drop_stale_codes(self, out: Dict[str, list],
                          now: datetime) -> Dict[str, list]:
        """剔除标签落后超过停滞阈值的票（仅交易时段内生效）。

        期望标签取「当前墙钟下最新可能已闭合的 1m 标签」：下午 13:00–13:00:59
        还没有 13:01 根，期望回退到上午末根 11:30——否则跨午休首轮会把正常
        持仓全部误判为陈旧。
        """
        if not default_in_session(now):
            return out
        expected = self._expected_label(now)
        max_lag = max(1, int(self.minute_health.stall_timeout_seconds // 60))
        kept: Dict[str, list] = {}
        for code, bars in out.items():
            labels = [t for t in (parse_bar_time(b) for b in bars) if t is not None]
            if labels:
                lag = int((expected - max(labels)).total_seconds() // 60)
                if lag > max_lag:
                    logger.debug(
                        "本地分钟该票陈旧，本轮不采用 code=%s lag=%dmin", code, lag)
                    kept[code] = []
                    continue
            kept[code] = bars
        return kept

    @staticmethod
    def _expected_label(now: datetime) -> datetime:
        """当前墙钟下最新可能闭合的 1m 标签（下午首根 13:01 前回退 11:30）。"""
        if _PM_OPEN <= now.time() < _PM_FIRST_LABEL:
            return datetime.combine(now.date(), _AM_CLOSE)
        if now.time() < _AM_FIRST_LABEL:
            return datetime.combine(now.date(), _AM_OPEN)
        return now.replace(second=0, microsecond=0)

    def query_quote(self, code: str, period: str = "1m", count: int = 10) -> list:
        return self.query_quotes_batch([code], period, count).get(str(code), [])

    def _fallback_batch(self, codes, period: str, count: int) -> Dict[str, list]:
        if self._fallback is None:
            return {}
        return self._fallback.query_quotes_batch(codes, period, count)
