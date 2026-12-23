"""分钟级成交撮合 + 30 分钟入场确认取数（回测专用）。

背景（2026-11-30 核查结论）
--------------------------
旧组合回测在 T 日收盘价「成交」：信号、判据、成交三者同用当日日线收盘，
既不是实盘口径（实盘是 T 日盘后出池 → T+1 14:00–14:30 的 30 分钟根收线
确认 → 14:30–14:50 下单），也把收盘集合竞价与当日剩余走势带进成交价。
本模块只做两件事，供 ``backtest_engine.run_portfolio_backtest`` 调用：

1. **30 分钟确认取数**：由本地通达信 1 分钟原生文件（``.lc1``）聚合 30 分钟根，
   并只暴露「标签 ≤ 当日 14:30」的根给 ``core.chan.min30_entry_check``
   （底分型 + MACD 12/26/9 金叉，只认已闭合根）。
2. **成交价取数**：14:31–14:50 的 1 分钟成交量加权均价（VWAP），缺 1 分钟时
   按条降级为「14:30–15:00 那根 30 分钟根的开盘价」，再缺回落日线收盘并打标
   ——降级链与标签由引擎写入成交记录的 ``fill_source`` / ``fill_fallback``。

无未来函数的硬约束（本模块是唯一取数出口，断言都落在这里）：

- 确认框架 ``signal_frame`` 的上界固定为 ``T+1 14:30``，15:00 根永不进入判据；
- 成交窗口 ``window_quote`` 的下界固定为 ``14:31``（严格排除 14:30 及以前），
  上界 14:50，15:00 根只用于「收盘一致性校验」，不参与成交价；
- 一致性校验（``audit_day``）只读历史已落盘数据，不修改任何日线缓存。

数据来源与格式
--------------
``<vipdoc>/<sh|sz>/minline/<sh|sz><code>.lc1``，每条 32 字节、小端：
``<HHfffffII`` = (date, minute, open, high, low, close, amount, volume, reserved)；
``date`` 解码 ``year = date // 2048 + 2004``、``month = (date % 2048) // 100``、
``day = (date % 2048) % 100``；``minute`` 为当日分钟数（571 = 09:31）。
``amount`` 单位元、``volume`` 单位股，故 VWAP = Σamount / Σvolume。

只读：不写任何文件；单票解析一次后常驻进程内（按代码 LRU 上限淘汰）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

#: 1 分钟原生文件记录格式（32 字节，小端）。
_REC = np.dtype([
    ("date", "<u2"), ("minute", "<u2"),
    ("open", "<f4"), ("high", "<f4"), ("low", "<f4"), ("close", "<f4"),
    ("amount", "<f4"), ("volume", "<u4"), ("reserved", "<i4"),
])

#: A 股 30 分钟桶的收线标签（分钟数）：10:00 / 10:30 / 11:00 / 11:30 /
#: 13:30 / 14:00 / 14:30 / 15:00。1 分钟标签落在桶内任一时刻即归入该桶。
_BUCKET_ENDS = np.array([600, 630, 660, 690, 810, 840, 870, 900], dtype=np.int64)

#: 收盘集合竞价/尾盘（14:57–15:00）：只用于诊断，不参与成交。
_TAIL_MINUTE = 900

#: 入场确认可用的 30 分钟收线标签（日内升序，与 A 股 8 个桶去掉 15:00 一致）：
#: ``confirm_mode="any_bar"`` 时按这个顺序逐根判，任一根成立即算数；
#: 15:00 根永不参与确认与成交（只做收盘一致性校验与估值）。
CONFIRM_BARS = ("10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30")

#: 常驻内存的票数上限（每票 30 分钟全历史约 8 根/日，1 分钟原始帧解析后丢弃）。
_MAX_CACHED_CODES = 64

#: 日线收盘与 1 分钟 15:00 收盘的容差：超过即视为「日线收盘不可信」。
CLOSE_TOLERANCE = 0.003

#: 日线成交量 / 1 分钟日内成交量之和 的下限：低于即视为日线为盘中残缺根。
VOLUME_RATIO_MIN = 0.95


def _hhmm(mm: int) -> str:
    return f"{mm // 60:02d}:{mm % 60:02d}"


def _parse_minutes(text: str) -> int:
    h, m = str(text).split(":")
    return int(h) * 60 + int(m)


@dataclass
class DayQuote:
    """单日成交/校验所需的分钟级事实（全部来自已闭合的 1 分钟根）。"""
    day: str
    vwap: Optional[float] = None          # 14:31–14:50 成交量加权均价
    open_1431: Optional[float] = None     # 窗口首根 1 分钟开盘（诊断用）
    window_volume: float = 0.0            # 窗口内成交量（股）
    window_bars: int = 0                  # 窗口内 1 分钟根数
    open_30m_next: Optional[float] = None  # 14:30–15:00 那根 30 分钟根的开盘
    close_1500: Optional[float] = None    # 15:00 根收盘（含收盘集合竞价）
    vol_total: float = 0.0                # 当日 1 分钟成交量合计
    vol_tail: float = 0.0                 # 14:57–15:00 成交量（集合竞价近似）
    n_bars: int = 0                       # 当日 1 分钟根数

    def as_dict(self) -> Dict[str, Any]:
        return {
            "day": self.day, "vwap": self.vwap, "open_1431": self.open_1431,
            "window_volume": self.window_volume, "window_bars": self.window_bars,
            "open_30m_next": self.open_30m_next, "close_1500": self.close_1500,
            "vol_total": self.vol_total, "n_bars": self.n_bars,
        }


@dataclass
class CodeMinute:
    """单票分钟事实：30 分钟全历史 + 逐日成交窗口报价。"""
    code: str
    path: str
    bars30: pd.DataFrame
    quotes: Dict[str, DayQuote] = field(default_factory=dict)

    # ---------- 判据（只读 ≤ 指定标签的 30 分钟根） ----------

    def signal_frame(self, day: str, label: str = "14:30") -> pd.DataFrame:
        """标签 ≤ ``day label`` 的 30 分钟根（判据唯一入口，不含未来根）。"""
        cut = f"{str(day)[:10]} {label}"
        b = self.bars30
        return b[b["date"] <= cut]

    def confirm(self, day: str, label: str = "14:30", tail: int = 0,
                mode: str = "last_bar") -> Dict[str, Any]:
        """T+1 的 30 分钟入场确认（底分型 + MACD 金叉，只认已闭合根）。

        ``tail`` > 0 时只取窗口内最后 ``tail`` 根（受 ``label`` 上界约束，不会
        引入未来根）；0 = 全历史（默认，口径最严格）。

        ``mode``（与实盘同一开关 ``chan.confirm_mode``）：
          * ``last_bar``（默认，现状）：只看 ``label`` 那一根（14:00–14:30 收线），
            金叉取「当根事件」（``dif[-2]<=dea[-2] and dif[-1]>dea[-1]``）；
          * ``any_bar``：``10:00…label`` 逐根判，任一根成立即算数，首个成立的根
            记在 ``hit_bar``；该根缺失（停牌/半天/无数据）就跳过，不拿上一根顶替。
          * ``state_bar``（2026-12-04）：只看 ``label`` 那一根，但金叉取「状态」
            （``dif[-1] > dea[-1]``，即金叉后未死叉），底分型仍要求为底；
          * ``alive_bar``（2026-12-04）：当日曾出现一次「事件成立」（金叉当根 +
            底分型），且 ``label`` 那一根仍是金叉状态 + 底分型——对应「盘中成立过、
            中间死叉过、14:30 又恢复成立」也算数，只要 14:30 收线时状态在。
        四种口径都只用 ≤ ``label`` 的根，15:00 根永不参与。
        """
        if str(mode) == "state_bar":
            return self._confirm_state(day, label, tail)
        if str(mode) == "alive_bar":
            return self._confirm_alive(day, label, tail)
        if str(mode) != "any_bar":
            from core.chan import min30_entry_check

            frame = self.signal_frame(day, label)
            if tail and tail > 0:
                frame = frame.iloc[-int(tail):]
            if frame is None or len(frame) < 30:
                return {"entry_ok": False, "detail": "30分钟数据不足", "bars": 0}
            out = dict(min30_entry_check(frame))
            out["bars"] = int(len(frame))
            out["last_label"] = str(frame["date"].iloc[-1])
            return out
        return self._confirm_any(day, label, tail)

    def _frame_at(self, day: str, label: str, tail: int = 0):
        """取「标签 ≤ day label」那一根收盘时的 30 分钟帧（该根必须真实存在）。"""
        cut = f"{str(day)[:10]} {label}"
        frame = self.bars30[self.bars30["date"] <= cut]
        if len(frame) == 0 or str(frame["date"].iloc[-1]) != cut or len(frame) < 30:
            return None
        if tail and tail > 0:
            frame = frame.iloc[-int(tail):]
        return frame

    def _confirm_state(self, day: str, label: str = "14:30",
                       tail: int = 0) -> Dict[str, Any]:
        """``state_bar``：只认 ``label`` 那一根，金叉按**状态**（未死叉）判。"""
        from core.chan import min30_state_check

        frame = self._frame_at(day, label, tail)
        if frame is None:
            return {"entry_ok": False, "detail": "30分钟数据不足或该根缺失",
                    "mode": "state_bar", "hit_bar": None, "checked_bars": [],
                    "hits": []}
        out = dict(min30_state_check(frame))
        out.update({"mode": "state_bar", "hit_bar": str(label) if out.get("entry_ok") else None,
                    "checked_bars": [str(label)], "hits": [str(label)] if out.get("entry_ok") else [],
                    "bars": int(len(frame)), "last_label": str(frame["date"].iloc[-1])})
        out["detail"] = "state_bar：%s 收线 %s" % (label, out.get("detail", ""))
        return out

    def _confirm_alive(self, day: str, label: str = "14:30",
                       tail: int = 0) -> Dict[str, Any]:
        """``alive_bar``：盘中曾「事件成立」+ ``label`` 根仍是金叉状态 + 底分型。

        对应口径：「10:00 起逐根判，成立→消失→又成立都允许，只要 14:30 收线时
        仍处于成立状态就成交」。与 ``any_bar`` 的区别是**不锁定首个命中根**，
        与 ``state_bar`` 的区别是**要求当日盘中确实出现过一次金叉当根**。
        """
        from core.chan import min30_entry_check, min30_state_check

        day = str(day)[:10]
        bars = [b for b in CONFIRM_BARS if b <= str(label)]
        checked: List[str] = []
        hits: List[str] = []
        for b in bars:
            frame = self._frame_at(day, b, tail)
            if frame is None:
                continue
            checked.append(b)
            if min30_entry_check(frame).get("entry_ok"):
                hits.append(b)
        last = self._frame_at(day, str(label), tail)
        end_state = dict(min30_state_check(last)) if last is not None else {
            "entry_ok": False, "detail": "该根缺失", "golden_state": False,
            "bottom_fractal": False}
        alive = bool(hits) and bool(end_state.get("entry_ok"))
        out = dict(end_state)
        out.update({
            "entry_ok": alive,
            "mode": "alive_bar",
            "hit_bar": hits[0] if hits else None,
            "hit_bars": hits,
            "checked_bars": checked,
            "crossed_bars": hits,
            "end_state_ok": bool(end_state.get("entry_ok")),
            "end_golden_state": bool(end_state.get("golden_state")),
            "end_bottom_fractal": bool(end_state.get("bottom_fractal")),
        })
        if alive:
            out["detail"] = ("alive_bar：盘中 %s 曾成立，%s 收线仍成立（%s）"
                             % ("/".join(hits), label, end_state.get("detail", "")))
        elif not hits:
            out["detail"] = ("alive_bar：%s 盘中均无「金叉当根+底分型」（共 %d 根）"
                             % ("/".join(checked) or "—", len(checked)))
        else:
            out["detail"] = ("alive_bar：盘中 %s 曾成立，但 %s 收线已不成立（%s）"
                             % ("/".join(hits), label, end_state.get("detail", "")))
        return out

    def _confirm_any(self, day: str, label: str = "14:30",
                     tail: int = 0) -> Dict[str, Any]:
        """``any_bar``：当日 10:00…14:30 逐根判定，取首个成立根（无则未成立）。"""
        from core.chan import min30_entry_check

        day = str(day)[:10]
        bars = [b for b in CONFIRM_BARS if b <= str(label)]
        checked: List[str] = []
        hits: List[str] = []
        first: Optional[Dict[str, Any]] = None
        last: Dict[str, Any] = {}
        for b in bars:
            cut = f"{day} {b}"
            frame = self.bars30[self.bars30["date"] <= cut]
            # 该根必须真实存在：缺失就跳过（不拿上一根顶替出结论）
            if len(frame) == 0 or str(frame["date"].iloc[-1]) != cut:
                continue
            if tail and tail > 0:
                frame = frame.iloc[-int(tail):]
            if len(frame) < 30:
                continue
            e = dict(min30_entry_check(frame))
            checked.append(b)
            last = {**e, "bar": b, "bars": int(len(frame)),
                    "last_label": str(frame["date"].iloc[-1])}
            if e.get("entry_ok"):
                hits.append(b)
                if first is None:
                    first = last
        if first is not None:
            out = dict(first)
            out["entry_ok"] = True
            out["hit_bar"] = first["bar"]
            out["detail"] = f"any_bar：首个成立 bar {first['bar']}（{first.get('detail', '')}）"
        else:
            out = dict(last)
            out["entry_ok"] = False
            out["hit_bar"] = None
            out["detail"] = (
                f"any_bar：{'/'.join(checked)} 共 {len(checked)} 根均未成立"
                + (f"（末根 {last['bar']}：{last.get('detail', '')}）"
                   if last.get("bar") else "（当日无 30 分钟根）"))
        out["checked_bars"] = checked
        out["hits"] = hits
        out["mode"] = "any_bar"
        return out

    # ---------- 成交（只读 14:31–14:50 的 1 分钟根） ----------

    def quote(self, day: str) -> Optional[DayQuote]:
        return self.quotes.get(str(day)[:10])


class MinuteProvider:
    """本地 1 分钟原生文件的只读取数器（解析一次、按代码缓存）。"""

    def __init__(self, root: Optional[str], window_start: str = "14:31",
                 window_end: str = "14:50", label: str = "14:30",
                 max_cached: int = _MAX_CACHED_CODES) -> None:
        self.root = self._normalize_root(root)
        self.window_start = _parse_minutes(window_start)
        self.window_end = _parse_minutes(window_end)
        self.label = str(label)
        self.max_cached = max(1, int(max_cached))
        self._cache: Dict[str, Optional[CodeMinute]] = {}
        self._order: List[str] = []
        self.errors: Dict[str, str] = {}

    # ---------- 路径 ----------

    @staticmethod
    def _normalize_root(root: Optional[str]) -> Optional[Path]:
        if not root:
            return None
        p = Path(str(root))
        if (p / "vipdoc").is_dir():
            return p / "vipdoc"
        return p if p.is_dir() else None

    @property
    def available(self) -> bool:
        return self.root is not None

    def _lc1_path(self, code: str) -> Optional[Path]:
        if self.root is None:
            return None
        code = str(code).zfill(6)
        # 与平台 engine.market_rules.exchange_dir_for_code 同规则（vendored 不反向
        # 依赖平台）：北交所 92xxxx 归 bj，900xxx 沪 B 仍归 sh。
        if code.startswith("92") or code[0] in ("4", "8"):
            market = "bj"
        elif code[0] in ("6", "9"):
            market = "sh"
        else:
            market = "sz"
        p = self.root / market / "minline" / f"{market}{code}.lc1"
        return p if p.is_file() else None

    # ---------- 取数 ----------

    def get(self, code: str) -> Optional[CodeMinute]:
        code = str(code).zfill(6)
        if code in self._cache:
            return self._cache[code]
        cm: Optional[CodeMinute] = None
        path = self._lc1_path(code)
        if path is not None:
            try:
                cm = self._load(code, path)
            except Exception as exc:  # noqa: BLE001 — 单票解析失败按无数据处理
                self.errors[code] = f"{type(exc).__name__}: {exc}"
                cm = None
        else:
            self.errors[code] = "缺少 .lc1"
        self._cache[code] = cm
        self._order.append(code)
        while len(self._order) > self.max_cached:
            old = self._order.pop(0)
            self._cache.pop(old, None)
        return cm

    def _load(self, code: str, path: Path) -> CodeMinute:
        raw = path.read_bytes()
        n = len(raw) // _REC.itemsize
        if n <= 0:
            raise ValueError("空文件")
        arr = np.frombuffer(raw[: n * _REC.itemsize], dtype=_REC)
        d = arr["date"].astype(np.int64)
        year = d // 2048 + 2004
        month = (d % 2048) // 100
        daym = (d % 2048) % 100
        minute = arr["minute"].astype(np.int64)
        # YYYYMMDDHHMM（12 位定长，避免逐行字符串拼接）
        stamp = (year * 10**8 + month * 10**6 + daym * 10**4
                 + (minute // 60) * 100 + (minute % 60))
        ts = pd.to_datetime(stamp, format="%Y%m%d%H%M")
        day_key = ts.strftime("%Y-%m-%d")

        df1 = pd.DataFrame({
            "day": day_key,
            "minute": minute,
            "open": arr["open"].astype(np.float64),
            "high": arr["high"].astype(np.float64),
            "low": arr["low"].astype(np.float64),
            "close": arr["close"].astype(np.float64),
            "amount": arr["amount"].astype(np.float64),
            "volume": arr["volume"].astype(np.float64),
        })
        df1 = df1.sort_values(["day", "minute"], kind="mergesort").reset_index(drop=True)

        # ---- 30 分钟聚桶（标签=桶终点） ----
        idx = np.searchsorted(_BUCKET_ENDS, df1["minute"].to_numpy(), side="left")
        bucket = _BUCKET_ENDS[np.clip(idx, 0, len(_BUCKET_ENDS) - 1)]
        df1["bucket"] = bucket
        g = df1.groupby(["day", "bucket"], sort=True)
        bars30 = pd.DataFrame({
            "open": g["open"].first(),
            "high": g["high"].max(),
            "low": g["low"].min(),
            "close": g["close"].last(),
            "volume": g["volume"].sum(),
            "amount": g["amount"].sum(),
        }).reset_index()
        bars30["date"] = (bars30["day"] + " "
                          + (bars30["bucket"] // 60).astype(int).astype(str).str.zfill(2)
                          + ":" + (bars30["bucket"] % 60).astype(int).astype(str).str.zfill(2))
        bars30 = bars30[["date", "open", "high", "low", "close", "volume", "amount",
                         "day", "bucket"]]

        # ---- 逐日成交窗口与收盘事实 ----
        win = df1[(df1["minute"] >= self.window_start) & (df1["minute"] <= self.window_end)]
        quotes: Dict[str, DayQuote] = {}
        for day, sub in win.groupby("day", sort=True):
            vol = float(sub["volume"].sum())
            amt = float(sub["amount"].sum())
            vwap = (amt / vol) if vol > 0 else float(sub["open"].iloc[0])
            quotes[day] = DayQuote(day=day, vwap=round(vwap, 4),
                                   open_1431=float(sub["open"].iloc[0]),
                                   window_volume=vol, window_bars=int(len(sub)))
        tot = df1.groupby("day")["volume"].sum()
        tail = df1[df1["minute"] >= _TAIL_MINUTE - 3].groupby("day")["volume"].sum()
        close15 = df1[df1["minute"] == _TAIL_MINUTE].set_index("day")["close"]
        nb = df1.groupby("day")["minute"].size()
        open_next = (bars30[bars30["bucket"] == _TAIL_MINUTE]
                     .set_index("day")["open"])
        for day in tot.index:
            q = quotes.get(day) or DayQuote(day=day)
            q.vol_total = float(tot.get(day, 0.0))
            q.vol_tail = float(tail.get(day, 0.0))
            q.n_bars = int(nb.get(day, 0))
            if day in close15.index:
                q.close_1500 = float(close15.loc[day])
            if day in open_next.index:
                q.open_30m_next = float(open_next.loc[day])
            quotes[day] = q
        return CodeMinute(code=code, path=str(path), bars30=bars30, quotes=quotes)

    # ---------- 成交价（降级链） ----------

    def fill(self, code: str, day: str, daily_close: Optional[float] = None,
             allow_30m_open: bool = True,
             allow_daily_close: bool = True,
             mode: str = "vwap") -> Dict[str, Any]:
        """T+1 成交价：窗口 VWAP → 30 分钟下一根开盘 → 日线收盘（逐级降级）。

        ``mode``（2026-12-01）：``vwap``（默认）＝14:31–14:50 的 1 分钟成交量加权
        均价；``first_tick``＝14:31 首分钟开盘价（等价 14:30 那根 30 分钟收盘），
        用于对照实盘「基准价 +1 tick」能挂到的价与回测假设差多少。两种口径都在
        同一窗口内成交，滑点/费用由引擎按同一套 ``cost`` 计算。

        返回 ``{price, source, fallback, detail}``；source ∈
        ``1m_vwap`` / ``1m_first_tick`` / ``30m_open`` / ``daily_close`` / ``none``。
        """
        cm = self.get(code)
        q = cm.quote(day) if cm is not None else None
        if str(mode).lower() == "first_tick" and q is not None and q.open_1431:
            return {"price": float(q.open_1431), "source": "1m_first_tick",
                    "fallback": False,
                    "detail": (f"{_hhmm(self.window_start)} 首分钟开盘价"
                               f"（等价 14:30 那根 30 分钟收盘）")}
        if q is not None and q.vwap and q.vwap > 0 and str(mode).lower() != "first_tick":
            return {"price": float(q.vwap), "source": "1m_vwap", "fallback": False,
                    "detail": f"{_hhmm(self.window_start)}-{_hhmm(self.window_end)} "
                              f"VWAP（{q.window_bars} 根、量 {int(q.window_volume)} 股）"}
        if allow_30m_open and q is not None and q.open_30m_next:
            return {"price": float(q.open_30m_next), "source": "30m_open", "fallback": True,
                    "detail": "缺 1 分钟窗口：改按 14:30–15:00 那根 30 分钟根开盘成交"}
        if allow_daily_close and daily_close and float(daily_close) > 0:
            return {"price": float(daily_close), "source": "daily_close", "fallback": True,
                    "detail": "缺分钟数据：回落日线收盘（已打 fill_fallback 标）"}
        return {"price": None, "source": "none", "fallback": True, "detail": "无可用成交价"}

    # ---------- 日线一致性校验 ----------

    def audit_day(self, code: str, day: str,
                  daily_close: Optional[float] = None,
                  daily_volume: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """日线 vs 1 分钟的收盘/成交量一致性（数据层校验，只读）。

        2026-11-30 实证：vendored 日线缓存当日行由 10:01 的盘中快照落盘
        （``saved_at=2026-11-30T10:01``，volume 只有前 30 分钟），收盘价实为
        10:00 价。此类行既不能当收盘成交，也不能当持仓估值——判定条件：
        收盘偏离 > :data:`CLOSE_TOLERANCE` 或 日线量 < 1 分钟日内量的
        :data:`VOLUME_RATIO_MIN`。
        """
        cm = self.get(code)
        q = cm.quote(day) if cm is not None else None
        if q is None or q.close_1500 is None:
            return None
        dc = float(daily_close) if daily_close else None
        diff = (q.close_1500 / dc - 1.0) if dc and dc > 0 else None
        # 日线成交量单位是「手」（TQ 日线口径），1 分钟 ``.lc1`` 是「股」：
        # 按量级自归一（量级相差 ≥2 倍即判定为手），避免把单位差误报成残缺根。
        dv = float(daily_volume) if daily_volume else None
        unit = 1.0
        if dv and q.vol_total > 0 and dv < q.vol_total * 0.5:
            unit = 100.0
        ratio = (dv * unit / q.vol_total) if (dv and q.vol_total > 0) else None
        close_bad = diff is not None and abs(diff) > CLOSE_TOLERANCE
        vol_bad = ratio is not None and ratio < VOLUME_RATIO_MIN
        if not (close_bad or vol_bad):
            return None
        return {
            "code": str(code).zfill(6), "day": str(day)[:10],
            "daily_close": dc, "minute_close": q.close_1500,
            "close_diff_pct": round(diff * 100, 3) if diff is not None else None,
            "daily_volume": dv, "daily_volume_unit": "手" if unit == 100.0 else "股",
            "minute_volume": q.vol_total,
            "volume_ratio": round(ratio, 4) if ratio is not None else None,
            "kind": ("partial_daily_bar" if vol_bad else "close_mismatch"),
            "detail": (
                f"日线收盘{dc if dc is not None else '—'} vs 1分钟15:00收盘"
                f"{q.close_1500:.2f}"
                f"（{'' if diff is None else f'{diff * 100:+.2f}%'}），"
                f"日线量{int(dv or 0)}{'手' if unit == 100.0 else '股'} vs "
                f"1分钟日内量{int(q.vol_total)}股"
                f"（{'' if ratio is None else f'{ratio * 100:.1f}%'}）"
            ),
        }


def audit_daily_vs_minute(provider: MinuteProvider, code: str, day: str,
                          daily_close: Optional[float] = None,
                          daily_volume: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """模块级便捷入口（测试与诊断脚本使用）。"""
    return provider.audit_day(code, day, daily_close, daily_volume)
