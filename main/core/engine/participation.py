"""每日参与率 + 跨日累积成交模型（默认关闭）。

为什么需要它：现有撮合把「上一 bar 的信号」在下一根 bar 按开盘价一次性成交，
只要成交量闸/容量模型放行就是全额成交。真实账户做不到——单票日成交额里能吃到
的比例有限，大单必须拆成多日、多笔，且拆单会带来额外成本（每笔最低佣金）。

本模块只做**成交实现层**的一件事：把一笔 BUY 按「单根 bar 成交量占比 + 当日累计
占比」切成若干切片，逐切片成交，未完成部分跨交易日累积（残量顺延）。价格/费用/
滑点仍走既有 ``SimulatedDispatcher`` / ``ExecutionEngine``，不另开一套成本口径。

无前视的两条硬约束：
  1) 单根 bar 的可成交上限 = ``ratio × 该 bar 成交量``——bar 已闭合才有成交量，
     用它是合法的；
  2) **当日累计上限 = ratio × 前 5 个交易日日均成交量**（``build_volume_ref_by_day``，
     严格早于当日）。当日全天成交量在盘中是未来信息，绝不能用它给当日额度定上限
     ——这正是「用当日量算当日额度」的模型常见的隐性前视。

默认关闭时本模块不参与任何计算（引擎侧整段 if 跳过），逐位等于旧行为。
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import logging

import numpy as np

from .market_rules import exchange_dir_for_code, limit_ratio_for

logger = logging.getLogger(__name__)

#: 模型版本（写入 params_snapshot / validation_json，避免与旧结果混比）。
#: v2（2026-12-23 晚）：bar 级额度改为「日级额度的日内分摊」，不再是
#: 「ratio × 该 bar 量」——旧口径把 10% 乘了两次（日内实际只有全天约 0.21%）。
#: v3（2026-12-23 深夜）：补上 bar 级**物理上限**（k × 该切片自身成交量）、
#: bar_share 默认大幅下调（0.10 → 0.004）、max_days 默认下调为 2（旧默认 3）。
#: v4（2026-12-25，两处口径缺陷修正）——**v4 之前的结果不可与新结果直接对比**：
#:   1) ``bar_share`` 恢复「单根 bar 上限」语义：v2~v3 的实现用 ``max()`` 把它当成了
#:      下限，单根 bar 允许量可以超过 ``bar_share × 当日额度``。现改为
#:      ``min(上限, 当日剩余额度, 剩余股数)``；上限过紧（按上限逐 bar 做不完）时
#:      提升为「剩余需要量 ÷ 剩余槽位」并计 ``bar_cap_raised_count``；
#:   2) ``min_slice_amount`` 不再把不足最小金额的切片直接丢弃（低价小量股的残量
#:      会被逐 bar 跳过、静默作废并虚增 ``expired_qty``）：改为把剩余量合并到当前
#:      这一片一次做完（仍受物理上限 ``k × bar 量`` 与当日剩余额度约束），
#:      并计 ``min_slice_amount_bypassed_count`` / ``min_slice_amount_bypassed_qty``。
#: v3 之前的结果（记录 23/25/27/28）与 v4 结果同样不可混比。
PARTICIPATION_MODEL_VERSION = "daily_participation_v4"

DEFAULT_RATIO = Decimal("0.10")
DEFAULT_GRANULARITY = "5m"
#: 残量最多顺延几个交易日（0 = 不限）。语义按「信号产生后共成交几天」计：
#: 1 = 只在信号次日（第一个可交易日）成交，当日没做完的残量直接作废；
#: 2 = 信号次日 + 再顺延一个交易日（默认）；3 = 最多三个交易日，依此类推。
#: 超出后作废并计 expired_signals，不再占用次日现金。
DEFAULT_MAX_DAYS = 2
#: 单根 bar 最多吃掉「当日额度」的比例（**上限**，v4 修正语义）。默认 0.4%
#: （≈1/240 当日额度）：单切片参与率 ≈ bar_share × ratio × 48 ≈ 1.9%，
#: 冲击 ≈ 0.2% + 0.1×1.9% ≈ 0.39%，与日线口径（记录 5/26 的 0.24%~0.39%）
#: 同量级。旧默认 10% 会让单根 5m bar 吃掉 4.8 倍自身成交量（实测记录 27
#: 买均滑点 2.29%、年化 −2.4%）。
#: v4：该比例是**单根 bar 允许量的上限**，不再是「当日剩余额度均摊」的下限；
#: 上限过紧导致残量在剩余 bar 内做不完时按「剩余需要量 ÷ 剩余槽位」提升。
DEFAULT_BAR_SHARE = Decimal("0.004")
#: 单根 bar 的物理上限系数 k：单切片 ≤ k × 该切片自身成交量（默认 1.0 = 最多
#: 吃掉该 bar 全部成交量；0 = 关闭该物理上限，退回 v2 行为）。
DEFAULT_BAR_VOLUME_FACTOR = Decimal("1.0")
#: 单笔切片最小金额（元）：低于它的切片不切（否则「最低佣金 5 元」会把成本打爆，
#: 一笔 2000 元切片付 5 元佣金 = 25bps，模型会算出虚假的高成本）。
DEFAULT_MIN_SLICE_AMOUNT = Decimal("20000")

#: 周期 → (vipdoc 子目录, 扩展名)。5m 直接读原生 ``.lc5``（TDX 已按 5 分钟落盘，
#: 不再由 1m 聚合，省一次全文件解析）；``1m`` 读 ``.lc1``。
_BAR_FILE = {"1m": ("minline", "lc1"), "5m": ("fzline", "lc5")}

#: 通达信分钟记录（32 字节，小端）：date/minute 为编码整数，amount 单位元，
#: volume 单位**股**（与平台日线 Volume 同量纲，不做手→股换算）。
_LC_REC = np.dtype([
    ("date", "<u2"), ("minute", "<u2"),
    ("open", "<f4"), ("high", "<f4"), ("low", "<f4"), ("close", "<f4"),
    ("amount", "<f4"), ("volume", "<u4"), ("reserved", "<i4"),
])

#: 时间轴过滤：集合竞价前的记录（< 09:25）不参与成交切片。
_AUCTION_MINUTE = 9 * 60 + 25

#: 脏根**上侧**上限的容差（2026-12-25）：按「前收 × (1 + 板块涨跌停幅度)」判定，
#: 但涨跌停价本身有四舍五入（1 分钱）与 bar 内成交价微越板（贴板成交价按最后一
#: 笔/均价近似）的余量，故留「0.011 元 或 上限 × 0.1%」的容差（与
#: ``price_limit.check_bar_consistent_with_prev_close`` 同一口径），正常涨跌停
#: 内的 bar 绝不被误杀。
_UPPER_ABS_TOLERANCE = 0.011
_UPPER_REL_TOLERANCE = 0.001


def _to_decimal(value, default=None) -> Optional[Decimal]:
    if value is None:
        return default
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default


@dataclass
class ParticipationConfig:
    """参与率模型的 5 个参数（全部默认关闭/保守值）。"""

    enabled: bool = False
    ratio: Decimal = DEFAULT_RATIO
    granularity: str = DEFAULT_GRANULARITY
    max_days: int = DEFAULT_MAX_DAYS
    min_slice_amount: Decimal = DEFAULT_MIN_SLICE_AMOUNT
    #: 单根 bar 相对「当日额度」的**上限**比例（0,1]（v4：上限语义）。
    bar_share: Decimal = DEFAULT_BAR_SHARE
    #: bar 级物理上限系数 k：单切片 ≤ k × 该切片自身成交量（0=关闭，v3 参数）。
    bar_volume_factor: Decimal = DEFAULT_BAR_VOLUME_FACTOR
    #: 分钟根目录（``vipdoc`` 或其父目录）；None = 由 reader 用引擎配置推导。
    minute_root: Optional[str] = None
    #: 无可用分钟切片、但日线有量时的处置（可选；默认旧行为逐位不变）：
    #: ``fallback_open`` = 退化为当日开盘价单笔成交（旧行为）；
    #: ``reject`` = 拒绝开盘价单笔，留痕并顺延残量（防止名义盘中拆单、
    #:              实际仍在开盘集中成交）。
    zero_volume_policy: str = "fallback_open"

    @classmethod
    def from_portfolio(cls, portfolio, minute_root: Optional[str] = None
                       ) -> "ParticipationConfig":
        """从内存组合装配（字段缺失/非法一律回落默认，不抛错）。"""
        if portfolio is None:
            return cls()
        gran = str(getattr(portfolio, "intraday_granularity", None)
                   or DEFAULT_GRANULARITY).lower()
        if gran not in _BAR_FILE:
            gran = DEFAULT_GRANULARITY
        ratio = _to_decimal(getattr(portfolio, "daily_participation_ratio", None),
                            DEFAULT_RATIO)
        if ratio is None or ratio <= 0 or ratio > 1:
            ratio = DEFAULT_RATIO
        min_amt = _to_decimal(
            getattr(portfolio, "participation_min_slice_amount", None),
            DEFAULT_MIN_SLICE_AMOUNT)
        if min_amt is None or min_amt < 0:
            min_amt = DEFAULT_MIN_SLICE_AMOUNT
        try:
            max_days = int(getattr(portfolio, "participation_max_days",
                                   DEFAULT_MAX_DAYS))
        except (TypeError, ValueError):
            max_days = DEFAULT_MAX_DAYS
        share = _to_decimal(
            getattr(portfolio, "participation_bar_share", None), DEFAULT_BAR_SHARE)
        if share is None or share <= 0 or share > 1:
            share = DEFAULT_BAR_SHARE
        k_vol = _to_decimal(
            getattr(portfolio, "participation_bar_volume_factor", None),
            DEFAULT_BAR_VOLUME_FACTOR)
        if k_vol is None or k_vol < 0:
            k_vol = DEFAULT_BAR_VOLUME_FACTOR
        root = minute_root or getattr(portfolio, "minute_root", None)
        policy = str(getattr(portfolio, "participation_zero_volume_policy", None)
                     or "fallback_open").strip().lower()
        if policy not in ("fallback_open", "reject"):
            policy = "fallback_open"
        return cls(
            enabled=bool(getattr(portfolio, "daily_participation_enabled", False)),
            ratio=ratio,
            granularity=gran,
            max_days=max(max_days, 0),
            min_slice_amount=min_amt,
            bar_share=share,
            bar_volume_factor=k_vol,
            minute_root=str(root) if root else None,
            zero_volume_policy=policy,
        )

    def to_dict(self) -> dict:
        return {
            "model_version": PARTICIPATION_MODEL_VERSION,
            "enabled": bool(self.enabled),
            "daily_participation_ratio": float(self.ratio),
            "intraday_granularity": self.granularity,
            "participation_max_days": int(self.max_days),
            "participation_min_slice_amount": float(self.min_slice_amount),
            "participation_bar_share": float(self.bar_share),
            "participation_bar_volume_factor": float(self.bar_volume_factor),
            "minute_root": self.minute_root,
            "participation_zero_volume_policy": self.zero_volume_policy,
        }


@dataclass(frozen=True)
class MinuteSlice:
    """一根分钟/5 分钟 bar 的成交切片事实。"""
    label: str          # 桶末标签 "HH:MM"
    price: Decimal      # 成交均价近似
    volume: int         # 该 bar 成交量（股）
    price_source: str   # "vwap"（金额/量）或 "ohlc4"（(O+H+L+C)/4 兜底）


def _date_key(d: date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


class MinuteSliceReader:
    """按 (代码, 交易日) 读取本地分钟根，切成成交切片。

    只读 ``vipdoc``，不写盘、不改缓存文件；每票首次访问时**扫一遍日期列**建立
    「交易日 → 行区间」索引（交易日约 1.3k 个，索引几 KB），此后按日取行区间，
    内存增量与票数无关（mmap 只保留最近 ``mmap_cache`` 个）。
    """

    def __init__(self, root: Optional[str], *, mmap_cache: int = 512):
        self.root = Path(root) if root else None
        self._index: Dict[Tuple[str, str], Optional[tuple]] = {}
        self._mm: "OrderedDict[Tuple[str, str], np.memmap]" = OrderedDict()
        self._mm_limit = max(int(mmap_cache), 1)
        #: 缺文件/缺当日的票与周期（供结果里的可观测性统计）
        self.missing: Dict[str, int] = {}
        #: 参考价不合理的「脏根」累计条数与最近一次调用的明细（2026-12-24）。
        #: 逐根事件会把决策日志刷爆，故只在 reader 计数，由 book 按「订单·日」聚合留痕。
        self.rejected_bars = 0
        self.last_rejected_bars = 0
        #: 最近一次调用里「因价格高于前收×涨跌停上限被剔除」的根数（上侧口径，
        #: 2026-12-25）：与下侧脏根同计入 ``rejected_bars``/``last_rejected_bars``，
        #: 这里单独留一个明细数，供聚合留痕说明「脏在哪一侧」。
        self.last_rejected_above = 0
        #: 最近一次调用里「有量的 bar 全部被判为脏根」（当日无可用切片）
        self.last_all_rejected = False

    # ---------- 路径与索引 ----------

    @staticmethod
    def path_for(root: Optional[Path], code: str, granularity: str
                 ) -> Optional[Path]:
        """``vipdoc/{mkt}/{minline|fzline}/{mkt}{6位}.lc1|lc5``。

        代码一律先归一成 **6 位数字**：回测里的 ``stock_code`` 是 ``000006.SZ``
        形态，直接拼进文件名会得到 ``sz000006.SZ.lc5``（不存在的文件）——这正是
        首次全量回测里「14671 次退化成交」的根因，必须在此统一归一。
        """
        if root is None:
            return None
        sub = _BAR_FILE.get(granularity)
        if sub is None:
            return None
        digits = "".join(ch for ch in str(code or "") if ch.isdigit())
        if len(digits) != 6:
            return None
        market = exchange_dir_for_code(digits)
        if market is None:
            return None
        folder, ext = sub
        return root / market / folder / ("%s%s.%s" % (market, digits, ext))

    def _mmap(self, key: Tuple[str, str], path: Path, n: int) -> np.memmap:
        mm = self._mm.get(key)
        if mm is not None:
            self._mm.move_to_end(key)
            return mm
        mm = np.memmap(str(path), dtype=_LC_REC, mode="r", shape=(n,))
        self._mm[key] = mm
        while len(self._mm) > self._mm_limit:
            self._mm.popitem(last=False)
        return mm

    def _day_index(self, code: str, granularity: str) -> Optional[tuple]:
        """(days, starts, n)：``days`` 升序、``starts`` 为各日起始行号。"""
        key = (code, granularity)
        if key in self._index:
            hit = self._index[key]
            return hit
        path = self.path_for(self.root, code, granularity)
        result: Optional[tuple] = None
        if path is not None and path.is_file():
            size = path.stat().st_size
            n = size // _LC_REC.itemsize
            if n > 0:
                mm = np.memmap(str(path), dtype=_LC_REC, mode="r", shape=(n,))
                raw = np.asarray(mm["date"], dtype=np.int64)
                keys = ((raw // 2048 + 2004) * 10000
                        + ((raw % 2048) // 100) * 100 + (raw % 2048) % 100)
                if keys.size:
                    # 合法年份之外的记录（个别文件的头部/尾部垃圾）不参与索引：
                    # 先压在合法范围内，再按「与前一行不同」切日边界。
                    keys = np.clip(keys, 19900101, 21001231)
                    keys = np.maximum.accumulate(keys)
                    change = np.flatnonzero(keys[1:] != keys[:-1]) + 1
                    starts = np.concatenate((np.array([0], dtype=np.int64), change))
                    result = (keys[starts], starts, n)
                del mm
        elif path is not None:
            self.missing[granularity] = self.missing.get(granularity, 0) + 1
        self._index[key] = result
        return result

    # ---------- 取数 ----------

    def slices_for(self, code: str, day: date, granularity: str,
                   prev_close=None, limit_ratio=None
                   ) -> Optional[List[MinuteSlice]]:
        """当日成交切片（按标签升序）；``None`` = 无该日分钟数据。

        返回空列表 = 文件有该日但**全部零量**（停牌假根），与 None 区分开：
        前者是「停牌」，后者是「没有数据」（引擎分别留痕，绝不静默）。

        ``prev_close``（2026-12-24）：上一交易日收盘（日线口径），用于剔除脏根。
        vipdoc 的 ``.lc5/.lc1`` 尾部残留/异常记录会把成交均价算成 0.002 元这种量级
        （实测记录 33 有 3 笔卖出因此把参考价打到 0.002/0.004/0.005 元）；这类 bar
        整根跳过，并累计 ``rejected_bars``。阈值 = max(前收 × 0.5, 0.01) 元；取不到
        前收时退回「该日首根可用价 × 0.5」。

        ``limit_ratio``（2026-12-25，脏根**上侧**上限）：按板块涨跌停幅度判定
        「前收 × (1 + 幅度) + 容差」之上的 bar 同样是脏根（北交所 100~200 股的小额
        根实测出现偏离前收 30%~95% 的价格仍被采用）。默认 None → 按代码板块取
        ``market_rules.limit_ratio_for``（主板 10%、创业板/科创板 20%、北交所 30%）；
        取不到前收或幅度不可判定时**不做上侧过滤**（fail-open，与既有下侧口径一致）。
        """
        self.last_rejected_bars = 0
        self.last_rejected_above = 0
        self.last_all_rejected = False
        idx = self._day_index(code, granularity)
        if idx is None:
            return None
        days, starts, n = idx
        want = _date_key(day)
        pos = int(np.searchsorted(days, want, side="left"))
        if pos >= len(days) or int(days[pos]) != want:
            return None
        begin = int(starts[pos])
        end = int(starts[pos + 1]) if pos + 1 < len(starts) else n
        key = (code, granularity)
        path = self.path_for(self.root, code, granularity)
        if path is None:
            return None
        mm = self._mmap(key, path, n)
        block = mm[begin:end]
        minutes = np.asarray(block["minute"], dtype=np.int64)
        keep = minutes >= _AUCTION_MINUTE
        if not keep.any():
            return []
        block = block[keep]
        minutes = minutes[keep]
        open_ = np.asarray(block["open"], dtype=np.float64)
        high = np.asarray(block["high"], dtype=np.float64)
        low = np.asarray(block["low"], dtype=np.float64)
        close = np.asarray(block["close"], dtype=np.float64)
        amount = np.asarray(block["amount"], dtype=np.float64)
        volume = np.asarray(block["volume"], dtype=np.int64)
        # 成交均价近似（标注口径用）：有量价 → 量加权均价（VWAP）；
        # 缺金额（amount<=0）但四价齐全 → (O+H+L+C)/4。
        vwap_ok = (amount > 0) & (volume > 0)
        with np.errstate(divide="ignore", invalid="ignore"):
            vwap = np.where(vwap_ok, amount / np.maximum(volume, 1), 0.0)
        ohlc4 = (open_ + high + low + close) / 4.0
        prices = np.where(vwap_ok, vwap, ohlc4)
        # 参考价合理性下限（见 docstring）：有量的 bar 才可能成交，故只判有量的根。
        tradable = (prices > 0) & (volume > 0)
        floor = 0.01
        if prev_close is not None and float(prev_close) > 0:
            floor = max(float(prev_close) * 0.5, 0.01)
        elif tradable.any():
            floor = max(float(prices[tradable][0]) * 0.5, 0.01)
        bad = tradable & (prices < floor)
        # 上侧上限（2026-12-25）：前收 × (1 + 板块涨跌停幅度) + 容差。缺前收/幅度
        # 不可判定时不判（fail-open）；有前收即必判——脏根的典型形态是「量极小、
        # 价格离谱」，下侧 0.5 倍只挡得住向下那一半。
        ceiling = None
        ratio = limit_ratio
        if ratio is None:
            try:
                ratio = limit_ratio_for(code)
            except Exception:  # noqa: BLE001 — 板块不可判定 → 不做上侧过滤
                ratio = None
        if ratio is not None and prev_close is not None and float(prev_close) > 0:
            ceiling = float(prev_close) * (1.0 + float(ratio))
            ceiling += max(_UPPER_ABS_TOLERANCE, ceiling * _UPPER_REL_TOLERANCE)
            over = tradable & (prices > ceiling)
            n_over = int(over.sum())
            if n_over:
                self.last_rejected_above = n_over
                bad = bad | over
        n_bad = int(bad.sum())
        if n_bad:
            self.last_rejected_bars = n_bad
            self.rejected_bars += n_bad
            self.last_all_rejected = not bool((tradable & ~bad).any())
            prices = np.where(bad, 0.0, prices)
            volume = np.where(bad, 0, volume)
            if not (tradable & ~bad).any():
                return []          # 当日有量的 bar 全是脏根 → 无可用切片
        out: List[MinuteSlice] = []
        for i in range(len(prices)):
            price = float(prices[i])
            if not (price > 0):
                continue
            mm_i = int(minutes[i])
            out.append(MinuteSlice(
                label="%02d:%02d" % (mm_i // 60, mm_i % 60),
                price=Decimal(repr(round(price, 4))),
                volume=int(volume[i]),
                price_source="vwap" if bool(vwap_ok[i]) else "ohlc4",
            ))
        return out


def _percentile(sorted_values: List[float], q: float) -> Optional[float]:
    """最近秩分位（无插值，样本少时也稳定）。"""
    if not sorted_values:
        return None
    if q <= 0:
        return sorted_values[0]
    idx = int(round(q * (len(sorted_values) - 1)))
    idx = min(max(idx, 0), len(sorted_values) - 1)
    return sorted_values[idx]


@dataclass
class FillOutcome:
    """一次「当日填充尝试」的结果（引擎据此决定是否把残量挂回队列）。"""
    status: str                 # filled / deferred / expired / suspended / no_data
    filled_qty: int = 0         # 当日成交股数
    remaining: int = 0          # 尚未成交股数（需回队时 > 0）
    days_used: int = 0          # 累计已消耗的「可交易日」数
    slices: int = 0             # 当日实际成交切片笔数


class ParticipationBook:
    """跨日残量账本：现金预留、切片规划、决策事件与统计。

    **买卖两侧同一套量约束**（2026-12-24）：
      * BUY：当日累计上限 = ratio × 前 5 日均量，残量占住现金预留、跨日顺延；
      * SELL：同一 ratio / bar_share / 物理上限 / max_days，但**额度独立**——卖出
        不占买入的当日额度（反过来也不占），且不预留现金（卖出只会回款）。卖出
        同样可顺延到 ``max_days``，不可卖（停牌/整日零量）时留痕
        ``participation_sell_blocked``。买卖互斥（同票卖出即撤未成交买单）由引擎
        侧仲裁，本模块只提供 ``cancel(gate=...)`` 的留痕入口。
    """

    def __init__(self, config: ParticipationConfig, recorder,
                 volume_ref_by_day: Dict[tuple, int],
                 cost_params: Optional[dict] = None,
                 reader: Optional[MinuteSliceReader] = None):
        self.config = config
        self.recorder = recorder
        self.volume_ref_by_day = volume_ref_by_day or {}
        self.reader = reader or MinuteSliceReader(config.minute_root)
        params = cost_params or {}
        self._min_commission = _to_decimal(
            params.get("min_commission"), Decimal("5")) or Decimal("5")
        self._buy_rate = _to_decimal(
            params.get("buy_commission_rate"), Decimal("0.00025")) or Decimal("0")
        self._transfer_rate = _to_decimal(
            params.get("transfer_fee_rate"), Decimal("0.00001")) or Decimal("0")
        #: (策略, 代码) → 残量现金预留（剩余股数 × 最后成交价 + 预估费用）
        self._reserved: Dict[Tuple[int, str], Decimal] = {}
        #: (策略, 代码, 首日) → 信号级统计（成交天数/股数）
        self._signals: Dict[tuple, dict] = {}
        #: 信号 → 当日进度（2026-12-25）：``{"day", "charged", "cap_used",
        #: "next_slice"}``。分钟周期策略同一交易日会被多根 bar 反复调用 ``fill``，
        #: 旧实现每次都 ``days_used += 1`` 并把当日额度/切片从零重发——max_days 被
        #: 当 bar 数消耗，且同一天的切片量被重复使用。这里按 (信号, 交易日) 记账：
        #: 一天只消耗一次额度、已尝过的切片不再重复计量。换日即重置，信号结项即丢弃。
        self._day_state: Dict[tuple, dict] = {}
        self._stats = {
            "fill_days": 0,
            "defer_days": 0,
            "suspended_days": 0,
            "no_data_days": 0,
            "fallback_days": 0,
            "no_history_days": 0,
            "fill_trades": 0,
            "filled_qty": 0,
            "expired_signals": 0,
            #: 过期作废的真实股数（与 expired_signals 同源，买入/卖出分开）
            "expired_qty": 0,
            "sell_expired_qty": 0,
            "cancelled_signals": 0,
            "completed_signals": 0,
            #: 当日额度用尽而停止成交的次数（订单·日）＝「被当日额度卡住」
            "day_cap_exhausted": 0,
            #: 分钟脏根过滤（订单·日 / 被跳过的 bar 数，2026-12-24）
            "minute_slice_rejected_days": 0,
            "minute_slice_rejected_bars": 0,
            #: 当日有量的 bar 全部是脏根 → 当日不成交、正常顺延（订单·日）
            "minute_slice_rejected_all_days": 0,
            # 卖出侧独立计数（2026-12-24）：与买入分开，历史买入口径不被改写。
            "sell_fill_days": 0,
            "sell_fill_trades": 0,
            "sell_filled_qty": 0,
            "sell_expired_signals": 0,
            "sell_cancelled_signals": 0,
            "sell_completed_signals": 0,
            "sell_carried_signals": 0,
            #: 不可卖（停牌/整日零量）被顺延的次数（订单·日）
            "sell_blocked_days": 0,
            #: 卖出席位当日额度用尽的次数（订单·日）
            "sell_day_cap_exhausted": 0,
        }
        self._daily_rates: List[float] = []
        #: 退化成交的**交易日集合**（去重）与该退化路径的尝试次数（订单·日）
        self._fallback_days_set: set = set()
        self._stats_extra = {
            "fallback_order_days": 0,
            #: 被 bar 级分摊上限卡住（成交 < 剩余）的切片数
            "bar_cap_limited_slices": 0,
            #: 跨日残量信号数（首次溢出到第二个交易日时记 1）
            "carried_signals": 0,
            #: 被「父订单单笔金额上限」裁掉的股数与触发信号数（切片不得绕开上限）
            "amount_cap_dropped_qty": 0,
            "amount_cap_trimmed_signals": 0,
            #: 被 bar 级物理上限（k × 该 bar 量）裁掉的股数与切片数（v3）
            "bar_volume_capped_qty": 0,
            "bar_volume_capped_slices": 0,
            #: bar_share 上限过紧、被提升为「剩余需要量 ÷ 剩余槽位」的切片数（v4）。
            #: 上限本身仍是上限：只有「按上限逐 bar 做不完」时才提升，避免残量
            #: 永远做不完；为 0 说明 bar_share 没有把残量卡死。
            "bar_cap_raised_count": 0,
            #: min_slice_amount 被绕过的切片数与被合并进来的股数（v4，买卖两侧合计）。
            #: 绕过 = 该片金额本不足最小金额，但不丢片，而是把剩余量合并到本片一次
            #: 做完（受物理上限与当日剩余额度约束）。
            "min_slice_amount_bypassed_count": 0,
            "min_slice_amount_bypassed_qty": 0,
        }
        self._fallback_dates: List[str] = []
        #: 成交价来源（逐切片计数）：vwap=金额/量；ohlc4=缺金额时用
        #: (O+H+L+C)/4 兜底；open=无分钟数据退化成交（按当日开盘价单笔）。
        #: open 只由退化路径写入，它不是 (O+H+L+C)/4 口径，不得记成 ohlc4。
        self._price_source: Dict[str, int] = {"vwap": 0, "ohlc4": 0, "open": 0}
        self._fill_days_per_signal: List[int] = []
        self._sell_fill_days_per_signal: List[int] = []
        #: 卖出侧逐日参与率（成交股数 / 当日成交量），用于证实「卖出不是一次性卖光」
        self._sell_daily_rates: List[float] = []

    # ---------- 现金预留 ----------

    @staticmethod
    def reservation_key(order) -> Tuple[int, str]:
        return (int(order.strategy_id), str(order.stock_code))

    def reserved_cash(self, exclude: Optional[Tuple[int, str]] = None) -> Decimal:
        total = Decimal("0")
        for key, value in self._reserved.items():
            if exclude is not None and key == exclude:
                continue
            total += value
        return total

    def _reserve(self, key, qty: int, price: Optional[Decimal]) -> None:
        if qty <= 0:
            self._reserved.pop(key, None)
            return
        if price is None or price <= 0:
            # 价格未知（当日无开盘价/首次顺延）：沿用上次预留，绝不凭空释放占用。
            return
        notional = Decimal(qty) * price
        fees = max(self._min_commission,
                   notional * (self._buy_rate + self._transfer_rate))
        self._reserved[key] = notional + fees

    # ---------- 信号级统计 ----------

    def _signal(self, order, day: date, side: str = "BUY") -> dict:
        first_day = getattr(order, "participation_first_day", None) or day
        key = (int(order.strategy_id), str(order.stock_code), first_day,
               str(side).upper())
        item = self._signals.get(key)
        if item is None:
            item = {
                "first_day": first_day,
                "side": key[3],
                "origin_qty": int(getattr(order, "participation_origin_qty", 0)
                                  or order.quantity),
                "filled_qty": 0,
                "fill_days": 0,
                # 该信号**实际成交过的交易日集合**（2026-12-25）：分钟周期策略同一
                # 交易日会被多根 bar 反复调用 fill()，按调用次数计天会把「平均成交
                # 天数」抬高（5m 一天 48 根 → 一天算成几十天）。这里按交易日去重，
                # 与 days_used（顺延天数只按交易日扣）同口径。
                "fill_day_set": set(),
                "last_day": day,
                "status": "open",
            }
            self._signals[key] = item
        item["last_day"] = day
        item["_key"] = key
        return item

    def _close_signal(self, item: dict, status: str) -> None:
        if item is None or item["status"] != "open":
            return
        item["status"] = status
        # 信号结项 → 丢弃「当日进度」（同 key 的新信号从零开始计额度/切片）
        self._day_state.pop(item.get("_key"), None)
        days = max(int(item["fill_days"]), 1)
        if item.get("side") == "SELL":
            self._sell_fill_days_per_signal.append(days)
        else:
            self._fill_days_per_signal.append(days)

    # ---------- 主动作：当日填充 ----------

    def fill(
        self,
        *,
        order,
        day: date,
        day_volume: Optional[float],
        day_open: Optional[Decimal],
        lot: int,
        fill_fn: Callable[[int, Decimal, int], Optional[object]],
        bar_time=None,
        total_cap_qty: Optional[int] = None,
        side: str = "BUY",
        prev_close=None,
    ) -> FillOutcome:
        """对一个订单执行当日切片填充（``side`` 默认 BUY；SELL 走同一套量规则）。

        ``fill_fn(qty, price, bar_volume)`` 由引擎提供：把本切片的价格/量喂给
        dispatcher 并调用 ``ExecutionEngine.execute``，返回成交事件或 None。

        ``total_cap_qty``（可选，仅 BUY）：该**父订单**的累计股数上限（单笔金额
        上限按信号价折算）。切片让每片单独过一次 ``execute``，而执行层的单笔上限
        只看本片金额，等于天然绕开 ``max_order_amount``；故必须在此按信号累计裁剪，
        超出部分直接丢弃（不成交、不预留、不跨日）。

        SELL（2026-12-24）与 BUY 共用 ratio / bar_share / 物理上限 / max_days，
        但**额度与现金预留互不相干**：卖出不占买入当日额度、不预留现金（只回款，
        且已成交切片的回款即时进可用现金），不可卖（停牌/整日零量）时留痕
        ``participation_sell_blocked`` 并顺延残量。
        """
        cfg = self.config
        side_key = "SELL" if str(side).upper() == "SELL" else "BUY"
        is_sell = side_key == "SELL"
        # 计数器前缀：买入沿用历史键名（结果与旧版逐字可比），卖出独立一套 sell_*
        pre = "sell_" if is_sell else ""
        code = str(order.stock_code)
        key = self.reservation_key(order)
        remaining = int(order.quantity)
        if remaining <= 0:
            return FillOutcome("filled", 0, 0)
        lot = max(int(lot or 1), 1)
        item = self._signal(order, day, side_key)
        days_used = int(getattr(order, "participation_days_used", 0) or 0)
        origin_qty = remaining
        # 当日进度（2026-12-25）：分钟周期策略同一交易日会被多根 bar 再次调用本方法
        # （残量回队后每根 bar 重试）。按 (信号, 交易日) 记账，保证：
        #   - ``charged``   一天只消耗一天顺延预算（max_days 语义是交易日，不是 bar）；
        #   - ``cap_used``  当日额度余额跨调用累计，同一天不会把额度重新发一遍；
        #   - ``next_slice`` 已尝过的切片不再重试，切片量不会被同一交易日重复使用。
        # 换日即重置；停牌/无数据（不消耗天数）的分支不落盘 charged，语义不变。
        day_state = self._day_state.get(item["_key"])
        if day_state is None or day_state.get("day") != day:
            day_state = {"day": day, "charged": False, "cap_used": 0,
                         "next_slice": 0}
            self._day_state[item["_key"]] = day_state

        # 父订单累计上限裁剪（见 docstring；仅 BUY 有单笔金额上限语义）
        if not is_sell:
            filled_before = max(
                int(getattr(order, "participation_origin_qty", 0) or 0) - remaining, 0)
            if total_cap_qty is not None:
                allowed = max(int(total_cap_qty) - filled_before, 0) // lot * lot
                if allowed < remaining:
                    dropped = remaining - allowed
                    self._stats_extra["amount_cap_dropped_qty"] += dropped
                    self._stats_extra["amount_cap_trimmed_signals"] += 1
                    self.recorder.record(
                        gate="participation_amount_capped", layer="execution",
                        action="cancel",
                        portfolio_id=int(order.portfolio_id or 0),
                        strategy_id=order.strategy_id, stock_code=code,
                        bar_time=bar_time, requested_qty=remaining, final_qty=allowed,
                        param_name="max_order_amount",
                        message=("单笔金额上限按父订单累计裁剪：已成交 %d 股 + 本日上限 %d 股"
                                 "，超出 %d 股直接丢弃（切片不得绕开单笔上限）"
                                 % (filled_before, allowed, dropped)),
                    )
                    remaining = allowed
                    if remaining <= 0:
                        self._reserved.pop(key, None)
                        self._close_signal(item, "completed")
                        self._stats["completed_signals"] += 1
                        return FillOutcome("filled", 0, 0, days_used, 0)

        prev5d = self.volume_ref_by_day.get((code, day))
        day_cap = None
        if prev5d and prev5d > 0:
            day_cap = int(cfg.ratio * Decimal(int(prev5d))) // lot * lot
        else:
            # 无前 5 日历史（新股/区间首日）：当日额度 fail-open（只受单 bar 限制），
            # 留事件说明，绝不静默当作「无限额度」。
            self._stats["no_history_days"] += 1
            self.recorder.record(
                gate="participation_no_history", layer="execution", action="allow",
                portfolio_id=int(order.portfolio_id or 0),
                strategy_id=order.strategy_id, stock_code=code,
                bar_time=bar_time, requested_qty=remaining,
                param_name="daily_participation_ratio",
                param_value=float(cfg.ratio),
                message="无前 5 个交易日日均量（新股/区间首日）：当日累计额度 fail-open，"
                        "仅按单根 bar 参与率约束",
            )

        slices = self.reader.slices_for(code, day, cfg.granularity,
                                        prev_close=prev_close)
        total_slice_vol = sum(s.volume for s in slices) if slices else 0
        day_vol = int(day_volume) if day_volume else 0
        # 脏根过滤的**聚合**留痕（每个订单·日一条，不逐根刷）：被跳过的 bar 本身
        # 不消耗顺延天数（也不视为停牌）；但当日若仍有残量，该日按正常交易日计入
        # 顺延预算（只有整日零量的停牌日才不计入）。
        rejected = int(getattr(self.reader, "last_rejected_bars", 0) or 0)
        rejected_above = int(getattr(self.reader, "last_rejected_above", 0) or 0)
        if rejected > 0:
            self._stats["minute_slice_rejected_days"] += 1
            self._stats["minute_slice_rejected_bars"] += rejected
            # 脏在哪一侧（2026-12-25）：下侧=前收×0.5 以下的残留根，上侧=超出
            # 板块涨跌停上限的根；两侧同计入 rejected，文案按实际成分说明。
            if rejected_above <= 0:
                side_note = "低于合理下限（前收×0.5 或 0.01 元）"
            elif rejected_above >= rejected:
                side_note = "高于合理上限（前收×(1+板块涨跌停幅度) + 容差）"
            else:
                side_note = ("越界（其中低于合理下限 %d 根、高于合理上限 %d 根）"
                             % (rejected - rejected_above, rejected_above))
            self.recorder.record(
                gate="minute_slice_rejected", layer="execution", action="skip",
                portfolio_id=int(order.portfolio_id or 0),
                strategy_id=order.strategy_id, stock_code=code,
                bar_time=bar_time, requested_qty=remaining,
                final_qty=rejected,
                message=("%s 分钟根参考价%s：跳过 %d "
                         "根脏根%s（脏根不视为停牌；当日仍有残量时该日按正常交易日"
                         "计入顺延预算，只有整日零量的停牌日不计入）"
                         % (cfg.granularity, side_note, rejected,
                            "；当日有量 bar 全为脏根 → 当日不成交、正常顺延"
                            if getattr(self.reader, "last_all_rejected", False)
                            else "")),
            )
        all_rejected = bool(getattr(self.reader, "last_all_rejected", False)) and day_vol > 0

        filled = 0
        trades = 0
        last_price: Optional[Decimal] = None

        if (not slices or total_slice_vol <= 0) and not all_rejected:
            # 无分钟数据 / 整日零量（停牌平盘假根）：
            #   有日线量 → 位置在 5m/1m 缺数据（如 2021-01-04~08 无 .lc5）→ 退化为
            #     「按当日开盘价单笔成交」，当日累计上限仍按 ratio×前5日均量；
            #   无日线量 → 真停牌 → 顺延且**不计天数消耗**（停牌日不是可交易日）。
            if day_vol <= 0:
                self._stats["suspended_days"] += 1
                if is_sell:
                    # 不可卖（停牌/整日零量）：绝不虚构成交，残量顺延并留痕
                    self._stats["sell_blocked_days"] += 1
                    self.recorder.record(
                        gate="participation_sell_blocked", layer="execution",
                        action="block",
                        portfolio_id=int(order.portfolio_id or 0),
                        strategy_id=order.strategy_id, stock_code=code,
                        bar_time=bar_time, requested_qty=remaining,
                        message="整日零量（停牌/无可成交量）：%s 分钟根无成交，"
                                "卖出残量 %d 股顺延且不计入顺延天数（不虚构成交）"
                                % (cfg.granularity, remaining),
                    )
                else:
                    self.recorder.record(
                        gate="participation_defer", layer="execution", action="defer",
                        portfolio_id=int(order.portfolio_id or 0),
                        strategy_id=order.strategy_id, stock_code=code,
                        bar_time=bar_time, requested_qty=remaining,
                        message="整日零量（停牌）：%s 分钟根无成交，残量顺延且不计入"
                                "顺延天数（停牌日不是可交易日）" % cfg.granularity,
                    )
                    self._reserve(key, remaining, last_price or day_open)
                return FillOutcome("suspended", 0, remaining, days_used, 0)
            if cfg.zero_volume_policy == "reject":
                # 可选严格档（默认关闭）：无有效分钟切片时拒绝按当日开盘价
                # 单笔成交，残量顺延、不预留现金、不虚构成交，并显式留痕。
                # 避免「名义参与率盘中拆单、实际仍在开盘集中竞价买入」。
                self._stats_extra["zero_volume_rejected_days"] = (
                    self._stats_extra.get("zero_volume_rejected_days", 0) + 1)
                self.recorder.record(
                    gate="participation_zero_volume_reject", layer="execution",
                    action="block",
                    portfolio_id=int(order.portfolio_id or 0),
                    strategy_id=order.strategy_id, stock_code=code,
                    bar_time=bar_time, requested_qty=remaining,
                    message=("无 %s 有效分钟切片，且已启用拒绝开盘价兜底："
                             "不按当日开盘价单笔成交，残量 %d 股顺延"
                             % (cfg.granularity, remaining)),
                )
                return FillOutcome("deferred", 0, remaining, days_used, 0)
            self._stats["no_data_days"] += 1
            self._stats_extra["fallback_order_days"] += 1
            _iso = day.isoformat()
            if _iso not in self._fallback_days_set:
                self._fallback_days_set.add(_iso)
                if len(self._fallback_dates) < 50:
                    self._fallback_dates.append(_iso)
            self.recorder.record(
                gate="participation_daily_fallback", layer="execution",
                action="fallback",
                portfolio_id=int(order.portfolio_id or 0),
                strategy_id=order.strategy_id, stock_code=code,
                bar_time=bar_time, requested_qty=remaining,
                message=("无 %s 分钟数据（本地 .lc%s 缺该日）：退化为按当日开盘价 %s "
                         "单笔成交，当日累计上限仍按 ratio×前5日均量"
                         % (cfg.granularity, "5" if cfg.granularity == "5m" else "1",
                            day_open)),
            )
            qty = remaining
            if day_cap is not None:
                # 当日额度余额（跨同一天的多次调用累计）：同一交易日的切片量不得
                # 因「回队后按当日开盘价重来」而被重复使用。
                qty = min(qty, max(day_cap - int(day_state["cap_used"]), 0))
            # v2：日级额度是唯一约束。此前这里还乘了一次「ratio × 当日全天量」，
            # 既重复乘比例，又用了**当日**成交量（开盘时不可知的未来信息）。
            qty = qty // lot * lot
            if qty > 0 and day_open and day_open > 0:
                trade = fill_fn(qty, day_open, day_vol)
                if trade is not None:
                    filled = int(getattr(trade, "quantity", 0) or 0)
                    trades = 1 if filled > 0 else 0
                    day_state["cap_used"] = int(day_state["cap_used"]) + filled
                    last_price = getattr(trade, "price", None) or day_open
                    # 如实标注：这条路径是「按当日开盘价单笔成交」，不是
                    # (O+H+L+C)/4 兜底，故记 open（旧代码误记成 ohlc4）。
                    self._price_source["open"] += 1
        else:
            # 当日额度已用量跨调用累计（见 day_state 说明）
            cap_used = int(day_state["cap_used"])
            n_slices = len(slices)
            for idx, sl in enumerate(slices):
                if idx < int(day_state["next_slice"]):
                    continue          # 本交易日已尝过的切片不重复计量
                day_state["next_slice"] = idx + 1
                if remaining <= 0:
                    break
                if sl.volume <= 0:
                    continue          # 零量 bar 不成交（停牌/无成交分钟）
                vol_cap = None
                if cfg.bar_volume_factor > 0:
                    vol_cap = int(
                        Decimal(int(sl.volume)) * cfg.bar_volume_factor) // lot * lot
                if day_cap is not None:
                    left = day_cap - cap_used
                    if left <= 0:
                        # 当日额度用尽：本日不再成交，残量顺延（留痕，供统计
                        # 「有多少笔被当日额度卡住」）。卖出席位额度独立，用它自己的
                        # 计数器，绝不与买入额度混算。
                        self._stats["sell_day_cap_exhausted" if is_sell
                                    else "day_cap_exhausted"] += 1
                        break
                    # v4 修（2026-12-25）：**bar_share 是单根 bar 的上限**。v2~v3 用
                    # ``max(剩余额度÷剩余 bar 数, bar_share×day_cap)`` 让它变成了下限，
                    # 单根 bar 允许量可以超过 ``bar_share × 当日额度``。现口径：
                    #   单根允许量 = min(bar_share × 当日额度, 当日剩余额度, 剩余股数)
                    # 上限过紧时（按上限逐 bar 成交在剩余槽位内做不完，或上限不足一手）
                    # 残量会永远做不完，故允许提升为「剩余需要量 ÷ 剩余槽位」（按手向下
                    # 取整，取保守侧），并计 ``bar_cap_raised_count``。
                    slots_left = max(n_slices - idx, 1)
                    need = min(left, remaining)
                    bar_cap = min(int(Decimal(day_cap) * cfg.bar_share), need)
                    if bar_cap < lot or bar_cap * slots_left < need:
                        raised = need // slots_left           # 剩余 / 剩余槽位
                        raised = max(raised // lot * lot, lot)   # 按手向下取整，至少一手
                        bar_cap = max(bar_cap, min(raised, need))
                        self._stats_extra["bar_cap_raised_count"] += 1
                    bar_cap = min(bar_cap, left)
                else:
                    # 无前 5 日历史（新股/区间首日）：无日级额度可摊，退回
                    # 「该 bar 量 × ratio」这一保守物理口径（只会更少，不放大）。
                    bar_cap = int(cfg.ratio * Decimal(int(sl.volume)))
                # v3 物理上限（2026-12-23 深夜修）：单切片 ≤ k × 该 bar 自身成交量。
                # 没有这一层时，日级额度可以在**一根** 5m bar 里被吃干（bar_share=0.10
                # 时最多吃掉 4.8 倍单 bar 量），线性冲击随即把参与率推到 15%~98%、
                # 单笔滑点 2.29%（记录 27 实测），年化被拖到 −2.4%。k=0 关闭该上限。
                if vol_cap is not None and vol_cap < bar_cap:
                    _cut = bar_cap - vol_cap
                    bar_cap = vol_cap
                    self._stats_extra["bar_volume_capped_qty"] += _cut
                    self._stats_extra["bar_volume_capped_slices"] += 1
                    self.recorder.record(
                        gate="participation_bar_volume_capped",
                        layer="execution", action="clamp",
                        portfolio_id=int(order.portfolio_id or 0),
                        strategy_id=order.strategy_id, stock_code=code,
                        bar_time=bar_time, requested_qty=bar_cap + _cut,
                        final_qty=bar_cap,
                        param_name="participation_bar_volume_factor",
                        param_value=float(cfg.bar_volume_factor),
                        actual_value=float(int(sl.volume)),
                        message=("单根 bar 物理上限：本切片最多 %d 股 = %s × 该 bar "
                                 "成交量 %d 股，裁掉 %d 股（继续顺延到后续 bar，不在"
                                 "本 bar 成交）"
                                 % (bar_cap, cfg.bar_volume_factor,
                                    int(sl.volume), _cut)),
                    )
                bar_cap = bar_cap // lot * lot
                if bar_cap <= 0:
                    continue
                qty = min(remaining, bar_cap) // lot * lot
                if qty <= 0:
                    continue
                if day_cap is not None and qty < remaining:
                    self._stats_extra["bar_cap_limited_slices"] += 1
                notional = Decimal(qty) * sl.price
                # 切片过碎保护（v4 修，2026-12-25）：旧实现在「本可切更多但单笔金额
                # 过小」时直接 continue，低价小量股的残量会被逐 bar 跳过、静默作废
                # （``expired_qty`` 因此虚增）。现改为**不丢片**：把剩余量合并到当前
                # 这一片一次做完（仍受物理上限 k×bar 量 与当日剩余额度约束）；受物理
                # 上限约束一次做不完时按物理上限切，并计
                # ``min_slice_amount_bypassed_count`` / ``_qty``。
                # 剩余量本身就不足最小金额（qty == remaining）时无需绕过，直接成交。
                if notional < cfg.min_slice_amount and qty < remaining:
                    merged = (min(remaining, left) if day_cap is not None
                              else remaining)
                    if vol_cap is not None:
                        merged = min(merged, vol_cap)
                    merged = max(merged // lot * lot, qty)
                    self._stats_extra["min_slice_amount_bypassed_count"] += 1
                    if merged > qty:
                        self._stats_extra["min_slice_amount_bypassed_qty"] += (
                            merged - qty)
                        self.recorder.record(
                            gate="participation_min_slice_bypassed",
                            layer="execution", action="allow",
                            portfolio_id=int(order.portfolio_id or 0),
                            strategy_id=order.strategy_id, stock_code=code,
                            bar_time=bar_time, requested_qty=remaining,
                            final_qty=merged,
                            param_name="participation_min_slice_amount",
                            param_value=float(cfg.min_slice_amount),
                            actual_value=float(notional),
                            message=("单笔切片金额 %s 元低于最小切片 %s 元：不丢片，"
                                     "把剩余量合并到本 bar 一次做完 %d 股（受物理上限 "
                                     "k×bar 量 与当日剩余额度约束）"
                                     % (notional.quantize(Decimal("0.01")),
                                        cfg.min_slice_amount, merged)),
                        )
                    qty = merged
                trade = fill_fn(qty, sl.price, int(sl.volume))
                if trade is None:
                    continue
                got = int(getattr(trade, "quantity", 0) or 0)
                if got <= 0:
                    continue
                filled += got
                cap_used += got
                remaining -= got
                trades += 1
                last_price = getattr(trade, "price", None) or sl.price
                self._price_source[sl.price_source] += 1
            # 当日额度已用量落回进度账（同一天后续 bar 重试时从这里续算）
            day_state["cap_used"] = int(cap_used)

        self._stats[pre + "fill_trades"] += trades
        self._stats[pre + "filled_qty"] += filled
        if filled > 0:
            item["filled_qty"] += filled
            # 成交天数按**交易日去重**（2026-12-25）：同一交易日多根 bar 各自成交
            # 只算 1 天，与 days_used 的「一天只扣一天」同口径。此前按 fill() 调用
            # 次数累加，分钟周期下「成交天数/平均成交天数」会虚高（5m 一天 48 根
            # bar → 单个信号能记几十天）。
            day_set = item.setdefault("fill_day_set", set())
            if day not in day_set:
                day_set.add(day)
                item["fill_days"] = len(day_set)
                self._stats[pre + "fill_days"] += 1
            if day_vol > 0:
                (self._sell_daily_rates if is_sell
                 else self._daily_rates).append(filled / float(day_vol))
            self.recorder.record(
                gate=("participation_sell_fill" if is_sell else "participation_fill"),
                layer="execution", action="fill",
                portfolio_id=int(order.portfolio_id or 0),
                strategy_id=order.strategy_id, stock_code=code,
                bar_time=bar_time, requested_qty=origin_qty, final_qty=filled,
                param_name="daily_participation_ratio",
                param_value=float(cfg.ratio),
                actual_value=(float(filled) / float(day_vol)) if day_vol > 0 else None,
                message=("%s参与率成交：%d 笔切片成交 %d 股（当日量 %s 股的 %.2f%%，"
                         "当日累计上限 %s 股 = %s × 前5日均量），剩余 %d 股"
                         % ("卖出" if is_sell else "", trades, filled, day_vol,
                            100.0 * filled / day_vol if day_vol > 0 else 0.0,
                            day_cap if day_cap is not None else "无（fail-open）",
                            cfg.ratio, remaining)),
            )

        if remaining <= 0:
            if not is_sell:
                self._reserved.pop(key, None)
            self._close_signal(item, "completed")
            self._stats[pre + "completed_signals"] += 1
            return FillOutcome("filled", filled, 0, days_used, trades)

        # 残量顺延：本日「实际尝试过」才消耗一天预算（停牌/无数据已在上面 return）
        # 分钟周期策略同一天会被多根 bar 反复调用本方法（残量回队后每根 bar 重试）：
        # 交易日预算**当天只扣一次**，否则 max_days 会被 bar 数吃掉（5m 一天 48 根
        # bar 就能把 max_days=2 耗光）。停牌/无数据日并未走到这里，不计天数不变。
        if not day_state["charged"]:
            days_used += 1
            day_state["charged"] = True
        if all_rejected and filled == 0:
            # 当日全脏根：不成交也不退化为开盘价单笔，按正常交易日顺延（耗一天）
            self._stats["minute_slice_rejected_all_days"] += 1
        if days_used == 1:
            # 首个可交易日没能做完 → 该信号确实被容量约束「跨日」了（每信号记一次；
            # 纯停牌日不消耗天数，故不会误计）
            if is_sell:
                self._stats["sell_carried_signals"] += 1
            else:
                self._stats_extra["carried_signals"] += 1
        if not is_sell:
            self._reserve(key, remaining, last_price or day_open)
        if cfg.max_days > 0 and days_used >= cfg.max_days:
            self._stats["sell_expired_signals" if is_sell else "expired_signals"] += 1
            # 过期股数（P1，2026-12-24）：详情页「残量过期 笔 / 股」的股数口径，
            # 与笔数同源（每次都取真正被作废的残量 remaining），不另造数。
            self._stats[pre + "expired_qty"] += remaining
            self._close_signal(item, "expired")
            if not is_sell:
                self._reserved.pop(key, None)
            self.recorder.record(
                gate=("participation_sell_expired" if is_sell
                      else "participation_expired"),
                layer="execution", action="cancel",
                portfolio_id=int(order.portfolio_id or 0),
                strategy_id=order.strategy_id, stock_code=code,
                bar_time=bar_time, requested_qty=remaining,
                param_name="participation_max_days",
                param_value=float(cfg.max_days),
                message=("%s残量顺延已满 %d 个交易日仍未完成：作废 %d 股"
                         "（不再计入成交）"
                         % ("卖出" if is_sell else "参与率", cfg.max_days, remaining)),
            )
            return FillOutcome("expired", filled, 0, days_used, trades)
        self.recorder.record(
            gate=("participation_sell_defer" if is_sell else "participation_defer"),
            layer="execution", action="defer",
            portfolio_id=int(order.portfolio_id or 0),
            strategy_id=order.strategy_id, stock_code=code,
            bar_time=bar_time, requested_qty=remaining,
            param_name="participation_max_days",
            param_value=float(cfg.max_days),
            actual_value=float(days_used),
            message=("%s残量 %d 股顺延至下一交易日（已用 %d/%d 个交易日%s）"
                     % ("卖出" if is_sell else "参与率", remaining,
                        days_used, cfg.max_days,
                        "" if is_sell else "，预留现金 %s 元"
                        % self._reserved.get(key, Decimal("0")))),
        )
        return FillOutcome("deferred", filled, remaining, days_used, trades)

    # ---------- 信号失效作废 ----------

    def cancel(self, strategy_id: int, stock_code: str, *, bar_time=None,
               reason: str = "", gate: Optional[str] = "participation_cancelled"
               ) -> bool:
        """信号失效（卖出信号/风控触发/清仓）→ 残量立即作废并留痕。

        ``gate``：留痕闸门名；``None`` = 静默（由调用方自己按订单粒度留痕，避免
        同一笔撤单记两条事件）。
        """
        key = (int(strategy_id), str(stock_code))
        reserved = self._reserved.pop(key, None)
        hit = False
        for item_key, item in self._signals.items():
            if item_key[0] == key[0] and item_key[1] == key[1] and item["status"] == "open":
                self._close_signal(item, "cancelled")
                # 按方向分计（P1，2026-12-24）：cancelled_signals 是买入侧计数器，
                # 卖出作废若混进来会让详情页「作废 / 占请求量」的分母口径失配。
                self._stats["sell_cancelled_signals" if item.get("side") == "SELL"
                            else "cancelled_signals"] += 1
                hit = True
        if (hit or reserved) and gate:
            self.recorder.record(
                gate=gate, layer="execution", action="cancel",
                portfolio_id=0, strategy_id=int(strategy_id), stock_code=str(stock_code),
                bar_time=bar_time,
                param_value=float(reserved) if reserved is not None else None,
                message="信号失效（%s）：参与率残量作废，释放预留现金"
                        % (reason or "卖出信号/风控/清仓"),
            )
        return hit or reserved is not None

    # ---------- 结果 ----------

    def result(self) -> dict:
        rates = sorted(self._daily_rates)
        sell_rates = sorted(self._sell_daily_rates)
        days = sorted(float(x) for x in self._fill_days_per_signal)
        sell_days = sorted(float(x) for x in self._sell_fill_days_per_signal)
        out = dict(self._stats)
        out["fallback_days"] = len(self._fallback_days_set)
        out.update(self._stats_extra)
        #: 信号数按方向分开统计（新增键，不改历史键语义）
        out["signals_total"] = sum(
            1 for it in self._signals.values() if it.get("side") != "SELL")
        # 卖出完成率的分母必须与买入侧同口径：**创建过的** SELL 信号数。
        # 旧口径取「已结信号数」（_sell_fill_days_per_signal 只在 close 时追加），
        # 未结的顺延中信号被排除在分母外，卖出完成率因此系统性偏高
        # （如 10 个卖出信号只结了 3 个且都完成 → 显示 100% 而非 30%）。
        out["sell_signals_total"] = sum(
            1 for it in self._signals.values() if it.get("side") == "SELL")
        #: 卖出侧请求股数（详情页「完成率（股数）」的分母）：Σ 各 SELL 信号的
        #: 原始请求量 origin_qty（信号创建时冻结，跨日顺延不重复计入）。
        out["sell_requested_qty"] = sum(
            int(it.get("origin_qty") or 0)
            for it in self._signals.values() if it.get("side") == "SELL")
        signals_total = out["signals_total"]
        out.update({
            "model_version": PARTICIPATION_MODEL_VERSION,
            "enabled": True,
            "daily_participation_ratio": float(self.config.ratio),
            "intraday_granularity": self.config.granularity,
            "participation_max_days": int(self.config.max_days),
            "participation_min_slice_amount": float(self.config.min_slice_amount),
            "participation_bar_share": float(self.config.bar_share),
            "participation_bar_volume_factor": float(self.config.bar_volume_factor),
            "signals_total": signals_total,
            #: 因容量被跨日的信号占比（跨日信号 / 全部信号）
            "carried_ratio": (self._stats_extra["carried_signals"] / signals_total
                              if signals_total else None),
            "daily_participation_p50": _percentile(rates, 0.50),
            "daily_participation_p90": _percentile(rates, 0.90),
            "daily_participation_max": rates[-1] if rates else None,
            "daily_participation_samples": len(rates),
            "avg_fill_days": (sum(days) / len(days)) if days else None,
            "signal_count": len(days),
            # 卖出侧对称指标（2026-12-24）：卖出也被切片/顺延，故同样给出逐日
            # 参与率分布与平均成交天数，用于回答「卖出是否一次卖光」。
            "sell_avg_fill_days": ((sum(sell_days) / len(sell_days))
                                   if sell_days else None),
            "sell_signal_count": len(sell_days),
            "sell_daily_participation_p50": _percentile(sell_rates, 0.50),
            "sell_daily_participation_p90": _percentile(sell_rates, 0.90),
            "sell_daily_participation_max": sell_rates[-1] if sell_rates else None,
            "sell_daily_participation_samples": len(sell_rates),
            "price_source": dict(self._price_source),
            "fallback_days_list": list(self._fallback_dates),
            "missing_files": dict(self.reader.missing),
            "open_reservations": len(self._reserved),
            "note": ("v4 分层：日级参与率是唯一总量约束（当日累计上限 = ratio × 前 5 个"
                     "交易日日均量，不含当日，无前视）；单根 bar 允许量 = "
                     "min(participation_bar_share × 当日额度, 当日剩余额度, 剩余股数)"
                     "——bar_share 是**上限**（v4 修正，此前被当成下限）；上限过紧导致"
                     "残量在剩余 bar 内做不完时，按「剩余需要量 ÷ 剩余槽位」提升并计 "
                     "bar_cap_raised_count。最后受 bar 级物理上限 k × 该 bar 自身成交量"
                     "（participation_bar_volume_factor）封顶，超出部分不在该 bar 成交、"
                     "继续顺延。最小切片金额不足时**不丢片**：把剩余量合并到当前片一次"
                     "做完（受物理上限与当日剩余额度约束），计 "
                     "min_slice_amount_bypassed_count/_qty，故 expired_qty 只含真正到期的"
                     "残量。成交价取该 bar 量加权均价，缺金额时用 (O+H+L+C)/4 并以 "
                     "price_source 标注；无分钟数据退化为按当日开盘价单笔成交时记 "
                     "price_source=open。卖出（SELL）走同一套量规则与 max_days，但额度"
                     "独立（不占买入当日额度）、不预留现金，不可卖时留痕 "
                     "participation_sell_blocked。注意：v4 与 v3 及更早的参与率结果是"
                     "不同口径，不可直接对比"),
        })
        return out
