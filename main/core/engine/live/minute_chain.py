"""实盘盘中分钟取数链：自有库 → 盘中快照 → 通达信本地（末级兜底/对账）。

规范（2026-11-25）：自有库已部署、TQ 常在线；通达信本地 ``.lc1`` 的新鲜度
依赖外部「数据下载工具」，可能忘开（盘中本地扫描为空/陈旧）。因此判定用价
的取源顺序固定为：

1. 自有分钟库（``StoreFirstMinuteDispatcher``，包在本链**外层**）；
2. 盘中快照合成（``SnapshotQuoteDispatcher``，5s 采样、盘中实时）；
3. 通达信本地 ``.lc1``（``NativeMinuteDispatcher``，末级兜底与对账源）。

本类只实现「快照优先、本地兜底」这一层，不绕过任何既有质量闸：

- 先问快照；某票为空才问通达信本地；本地结果仍由 ``NativeMinuteDispatcher``
  自身的当日过滤（非当日根一律丢弃）、未闭合根丢弃、冻结段丢弃、健康态停滞
  回落兜住——本类不做第二套口径；
- 返回的每根 bar 标 ``price_source``（``snapshot`` / ``tdx_local``），供判定价
  留档、事件解释与事后回放区分来源；自有库层在外层另标 ``store``；
- 取源层级发生变化时回调 ``on_source_fallback`` **一次**（首次降级到本地 /
  恢复快照主源），不逐轮刷屏；
- 任一源异常都不得阻断主链路：快照异常按空处理并尝试本地，本地异常按空处理。

时间语义：naive datetime，按 Asia/Shanghai 处理（与引擎其余部分一致）。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Callable, Dict, List, Optional

from .timing import now_shanghai

logger = logging.getLogger("core.engine.live.minute_chain")

SOURCE_SNAPSHOT = "snapshot"
SOURCE_TDX_LOCAL = "tdx_local"


class SnapshotFirstMinuteDispatcher:
    """BarPoller 行情适配器：快照合成优先，通达信本地末级兜底。

    与 ``SnapshotQuoteDispatcher`` / ``NativeMinuteDispatcher`` 同构
    （``query_quotes_batch`` / ``query_quote``）；``bars_explicitly_completed``
    两者都只返回已闭合 bar，故本链也标记为 True。
    """

    supports_batch_quote = True
    bars_explicitly_completed = True
    #: 本层取源优先级；外层优先读层会再前置 ``store``（自有库）。
    source_chain = (SOURCE_SNAPSHOT, SOURCE_TDX_LOCAL)

    def __init__(
        self,
        snapshot,
        native=None,
        clock: Callable[[], datetime] = now_shanghai,
    ) -> None:
        self._snapshot = snapshot
        self._native = native
        self._clock = clock
        #: 层级变化回调（引擎挂到 risk 事件流）。
        self.on_source_fallback: Callable[[dict], None] = lambda payload: None
        # 当前生效层级：快照优先为常态，本地只在快照缺该票时接管。
        self._route = SOURCE_SNAPSHOT

    # --- 供下游自动发现（MarketDataService 聚合兜底 / 健康态展示）---

    @property
    def synthesizer(self):
        """底层快照合成器（1m → 5m/15m/30m/1h 聚合兜底用）。"""
        return getattr(self._snapshot, "synthesizer", None)

    @property
    def minute_health(self):
        """末级（通达信本地）健康态；未启用本地源时为 None。"""
        if self._native is None:
            return None
        return getattr(self._native, "minute_health", None)

    # --- 取数 ---

    def query_quotes_batch(
        self, codes, period: str = "1m", count: int = 10,
    ) -> Dict[str, list]:
        key = str(period)
        want = [str(c) for c in (codes or [])]
        n = max(int(count or 10), 2)
        if not want:
            return {}
        # 1) 快照优先
        snap = self._ask(self._snapshot, want, key, n, SOURCE_SNAPSHOT)
        out: Dict[str, list] = {}
        for code in want:
            bars = snap.get(code) or []
            if bars:
                out[code] = self._mark(bars, SOURCE_SNAPSHOT)
        # 2) 快照缺该票（未合成/冻结丢弃/拉取失败）→ 通达信本地末级兜底
        lacks = [c for c in want if not out.get(c)]
        native_codes: List[str] = []
        if lacks and self._native is not None:
            native = self._ask(self._native, lacks, key, n, SOURCE_TDX_LOCAL)
            for code in lacks:
                bars = native.get(code) or []
                if bars:
                    out[code] = self._mark(bars, SOURCE_TDX_LOCAL)
                    native_codes.append(code)
                else:
                    out[code] = []
        for code in lacks:
            out.setdefault(code, [])
        self._note_route(want, native_codes, key)
        return {code: out.get(code, []) for code in want}

    def query_quote(self, code: str, period: str = "1m", count: int = 10) -> list:
        return self.query_quotes_batch([code], period, count).get(str(code), [])

    # --- 内部 ---

    @staticmethod
    def _mark(bars: List[dict], source: str) -> List[dict]:
        """标注来源（复制 dict，避免污染合成器/原生存量对象）。"""
        return [dict(bar, price_source=source) for bar in bars or []]

    @staticmethod
    def _ask(dispatcher, codes: List[str], period: str, count: int,
             name: str) -> Dict[str, list]:
        """向单个源取数；异常一律按「该源本轮无数据」处理，绝不阻断主链路。"""
        if dispatcher is None:
            return {}
        try:
            return dispatcher.query_quotes_batch(codes, period, count) or {}
        except Exception:  # noqa: BLE001 — 单源异常不得阻断判定取数
            logger.warning(
                "分钟取数源异常，降级到下一级（source=%s period=%s codes=%d）",
                name, period, len(codes), exc_info=True)
            return {}

    def _note_route(self, want: List[str], native_codes: List[str],
                    period: str) -> None:
        """层级变化留痕：首次降级到本地 / 恢复快照主源，各留一次事件。"""
        route = SOURCE_TDX_LOCAL if native_codes else SOURCE_SNAPSHOT
        if route == self._route:
            return
        self._route = route
        now = self._clock()
        if route == SOURCE_TDX_LOCAL:
            message = (
                "盘中快照缺 %d/%d 只标的的 %s bar，降级通达信本地（末级兜底）"
                % (len(native_codes), len(want), period))
            logger.warning("%s（示例 %s）", message, native_codes[:10])
        else:
            message = "盘中快照已覆盖全部 %d 只标的的 %s bar，恢复快照主源" % (
                len(want), period)
            logger.info(message)
        payload = {
            "gate": "minute_source",
            "rule": ("native_fallback" if route == SOURCE_TDX_LOCAL
                     else "snapshot_primary"),
            "message": message,
            "period": period,
            "codes": len(native_codes),
            "sample": native_codes[:10],
            "at": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            self.on_source_fallback(payload)
        except Exception:  # noqa: BLE001 — 留痕失败不影响行情主链路
            logger.warning("分钟取源层级事件投递失败", exc_info=True)


__all__ = ["SnapshotFirstMinuteDispatcher", "SOURCE_SNAPSHOT", "SOURCE_TDX_LOCAL"]
