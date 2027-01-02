import json
import logging
import threading
import time
from datetime import date, timedelta

import pandas as pd
import polars as pl
from typing import Any, Dict, List, Callable, Optional, Tuple
from .kline_cache import default_cache
from .utils import (
    GATE, get_tdx_lock, get_tq, P2, P3, PRIORITY_NAMES, current_priority,
    gate_config, p2_fetch_timeout_seconds, parse_priority,
    TDXConnectionError, TDXLockTimeout, TdxFetchTimeout,
)

logger = logging.getLogger(__name__)

#: 需要「按自然周分段」取数的分钟周期。分钟级数据量 ∝ 时间跨度 × 股票数：
#: 2026-12-25 py-spy 实测 ``get_market_data(period="1m", count=-1, start=20240830,
#: end=20261225)`` 60 只 = 8.4M 根 bar，单次 317–342s；同日根因是 1m 被套用了
#: 日线的 640 天预热窗口 → 窗口越长越慢。仅按自然月分段后单片仍要 21–39s（60 只
#: × 1 个月）；故改为「时间跨度按自然周 + 股票分片按周期收紧」双重限制
#: （见 :func:`minute_stock_chunk`），段与段、片与片之间释放闸。
#: 日线/周线/月线不参与分段（数据量小两个量级，分片规则保持不变）。
_SEGMENTED_PERIODS = frozenset({"1m", "5m", "15m", "30m", "1h"})

#: 分钟周期单片目标 bar 数：单片耗时 ≈ bar 数 × 单根成本。2026-12-25 实测
#: **208–387µs/根**（旧模型 38µs/根是 848 天长窗口的摊薄值，短窗口实测高一个
#: 量级）。取上限 387µs/根，按「单片 10s 级」留余量 → 约 25,000 根/片。
_MINUTE_UNIT_TARGET_BARS = 25_000

#: 分钟周期每交易日 bar 数（1h=4 根），用于把目标根数反推成股票分片大小。
_MINUTE_BARS_PER_DAY = {"1m": 240, "5m": 48, "15m": 16, "30m": 8, "1h": 4}

_YMD_FMT = "%Y%m%d"


def _parse_ymd(raw: str) -> Optional[date]:
    """``YYYYMMDD`` → date；空/非法返回 None（分段退化为不分段）。"""
    text = str(raw or "").strip()
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:]))
    except ValueError:
        return None


def week_segments(start: date, end: date) -> List[Tuple[date, date]]:
    """把 [start, end] 按**自然周**（周一–周日）切成闭区间段（无空隙、无重叠）。

    例：2026-07-29（周三）~2026-08-11 → [(07-29, 08-02), (08-03, 08-09),
    (08-10, 08-11)]。分段只影响「几次 TQ 调用」，合并由 :func:`merge_time_axis`
    还原为连续时间轴。
    """
    if end < start:
        return [(start, end)]
    out: List[Tuple[date, date]] = []
    cur = start
    while cur <= end:
        week_end = cur + timedelta(days=6 - cur.weekday())
        seg_end = min(week_end, end)
        out.append((cur, seg_end))
        cur = seg_end + timedelta(days=1)
    return out


def minute_stock_chunk(period: str, cap: int) -> int:
    """分钟周期的股票分片大小：按「单片目标 bar 数」反推，并受 ``cap`` 上限约束。

    每只每段根数 = 每交易日根数 × 5 个交易日（自然周）；``cap`` 为
    ``tq_gate.p2_chunk_size``（0/负数 = 不分片）。推算（2026-12-25 实测
    208–387µs/根，取上限）：
    - 1m：25,000 / (240×5) = 20 只 → 20×1200 = 24,000 根 ≈ 5.0–9.3s；
    - 5m：25,000 / (48×5) = 104 → 受 cap=60 限制，60×240 ≈ 3.0–5.6s；
    - 15m/30m/1h 同理命中 cap=60（每片根数更少，均 < 5s）。
    """
    if not cap or cap <= 0:
        return 0
    per_day = _MINUTE_BARS_PER_DAY.get(period)
    if not per_day:
        return cap
    size = _MINUTE_UNIT_TARGET_BARS // max(1, per_day * 5)
    return max(1, min(int(cap), int(size)))


class TdxFetchIncompleteError(RuntimeError):
    """分片合并把某只股票的有效数据整列弄丢（静默截断防护）。

    只在「某代码在单元响应里**有有效数据**、合并后却无有效数据」时抛：说明误用了
    ``merge_time_axis`` 合并跨股票分片，按时间轴去重把先到分片整列 NaN 化
    （2026-12-25 回测#2：1929 只按时间轴去重后只剩末尾 9 只，日志仍打印 1929）。

    注意区分「单元本来就没有效数据」（停牌/退市/通道争用返回全 NaN 空壳列）与
    「合并弄丢」：前者不抛本异常，走定向补取 + 告警 + 回测入口完整性闸
    （2026-12-26 11:41 误判事故）。
    """


def merge_time_axis(acc: Dict[str, Any], one: Dict[str, Any]) -> None:
    """把同一批股票、相邻时间段的原始行情按时间轴并入 ``acc``（原地）。

    口径：``pd.concat`` → index 去重保留后到值 → 按时间升序。分段边界可能被两端
    各返回一次（如同时含当月末日与次月首日前收），去重避免重复 bar。

    **只用于「同一批股票、不同时间段」**。跨股票分片必须用
    :func:`merge_stock_axis`：分片的列（股票）不同，按 index 去重会把先到的
    股票整列丢掉。
    """
    for field, df in (one or {}).items():
        prev = acc.get(field)
        if not isinstance(df, pd.DataFrame):
            acc.setdefault(field, df)
            continue
        if not isinstance(prev, pd.DataFrame) or prev.empty:
            acc[field] = df
            continue
        comb = pd.concat([prev, df])
        acc[field] = comb[~comb.index.duplicated(keep="last")].sort_index()


def merge_stock_axis(acc: Dict[str, Any], one: Dict[str, Any]) -> None:
    """把同一时间段、不同股票分片的原始行情按列（股票）并入 ``acc``（原地）。

    口径：``pd.concat(axis=1)``，与 ``_build`` / 汇总路径同形；各分片股票互不
    重叠，行索引取并集（某片缺的日期该片股票为 NaN，不影响其它股票）。
    """
    for field, df in (one or {}).items():
        if df is None:
            # 保留「该字段为空」的事实；已有值时不覆盖
            acc.setdefault(field, None)
            continue
        prev = acc.get(field)
        acc[field] = df if not isinstance(prev, pd.DataFrame) \
            else pd.concat([prev, df], axis=1)


def _frame_codes(fields: Optional[dict]) -> set:
    """{field: DataFrame} 里**有数据**的股票列（任一字段该列存在非空值即计入）。

    只数「列存在」不够：按时间轴误合并（concat 行对齐）时列会保留，但先到分片的
    整列在去重后全是 NaN，上层转换才把整只股票丢掉——2026-12-25 回测#2 落盘
    9/1929 就是这个形态，日志与列数都看不出截断。

    2026-12-26 瘦身：用 ``df.count()``（C 级非空计数）按列累加替代 ``notna()``
    布尔矩阵，且只在**合并后调用一次**，每个取数单元不再全表扫描。
    """
    total = None
    for df in (fields or {}).values():
        if not isinstance(df, pd.DataFrame) or df.empty:
            continue
        count = df.count()
        total = count if total is None else total.add(count, fill_value=0)
    if total is None:
        return set()
    return {str(c) for c, v in total.items() if v > 0}


def _column_codes(fields: Optional[dict]) -> set:
    """{field: DataFrame} 里出现的股票列（只看列名，零单元格扫描）。

    用于每个取数单元的记录与「合并丢列」审计；非空值统计统一延后到合并后
    由 :func:`_frame_codes` 做一次，避免每单元全表 ``notna()``。
    """
    codes: set = set()
    for df in (fields or {}).values():
        if isinstance(df, pd.DataFrame) and not df.empty:
            codes.update(str(c) for c in df.columns)
    return codes


def _call_with_time_limit(fn: Callable[[], Any], timeout: float, what: str) -> Any:
    """在独立线程里执行一次 P2/P3 取数，超过 ``timeout`` 秒抛 ``TdxFetchTimeout``。

    背景（2026-12-25 18:23 实盘阻断）：``tqcenter.get_market_data(count=-1)`` 单次
    RPC 卡死 >12 分钟不返回（tqcenter 侧 timeout_ms 实测不生效），P2 一直持着
    不可重入的通道闸 → 全部 P0（会话启动/心跳/持仓/委托查询）等闸 30s 后
    ``TDXLockTimeout``，通道被判离线并停买。

    TQ DLL 调用**不可中断**，Python 侧只能在总时限到达后放弃等待：异常抛出后由
    ``with get_tdx_lock(...)`` 的 finally 释放闸，上层按「本轮取数失败」处理。

    ``timeout <= 0`` 退回同步调用（旧行为，仅应急）；P0 路径不经过本函数，
    30s 等闸语义不变。
    """
    if timeout <= 0:
        return fn()
    box: Dict[str, Any] = {}

    def _run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 — 原样回抛给调用方
            box["error"] = exc

    worker = threading.Thread(target=_run, name="tq-fetch-%s" % what, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TdxFetchTimeout(
            "TQ 取数（%s）超过总时限 %.0fs 仍未返回：已放弃等待并释放通道闸，"
            "本轮按取数失败处理" % (what, timeout))
    error = box.get("error")
    if error is not None:
        raise error
    return box.get("value")


def _is_connection_error(exc: BaseException) -> bool:
    """识别「通达信通道不可用/未就绪」类错误（含 SDK 裸异常的文本特征）。

    tqcenter SDK 在通达信未启动/重启窗口里抛的是裸 ``Exception('初始化错误：
    请确认是否打开通达信客户端')``，不是平台的 ``TDXConnectionError``。这类错误
    必须与「个别坏数据的非法日期」区分：后者可逐股兜底跳过，前者逐股重试只会
    空转数百秒且最终空表，被上层误判「请检查日期区间与股票池成分」。

    2026-12-13 实证：通达信重启窗口 500 只逐只报「初始化错误」，耗时数百秒后
    空表 → 回测 failed 文案把用户误导去查股票池/日期。
    """
    if isinstance(exc, (TDXConnectionError, TDXLockTimeout)):
        return True
    text = str(exc)
    return any(kw in text for kw in (
        "初始化错误", "请确认是否打开通达信客户端", "请确认通达信已启动",
        "通达信已关闭", "未启动通达信", "tqcenter", "连接通达信失败",
    ))

_FIELDS = ["Open", "High", "Low", "Close", "Volume", "Amount"]

#: 平台取数默认复权口径 = **不复权（真实成交价）**。
#: 2026-11-22 口径决定：信号与记账统一用不复权原始价（公司行为按除权日显式入账），
#: 前复权/后复权降级为展示/对照。默认值在此集中定义，避免调用方漏传时静默漂回
#: 前复权（前复权因子随请求窗口变化，跨日持久化会产生假盈亏）。
DEFAULT_DIVIDEND_TYPE = "none"

# --- 午休幽灵 bar（13:00）---
# 批量 get_market_data(fill_data=True) 会把午休空档用「上一根 bar 收盘」填充：
# 在 11:30 后重复一根同样的数据并打 13:00 时间戳（1m/5m/15m/30m/1h 皆如此，
# 实测 30m = 9 根/日，13:00 与 11:30 的 OHLC 完全一致）。TQ 公式/通达信图表返回
# 逐 bar 真实序列，无此 bar；且 A 股分钟 bar 下午首根合法时间为
# 13:01/13:05/13:15/13:30/14:00，13:00 永远不可能真实存在，整根剔除安全。
# 不清掉会让 klines 时间轴多一根（9 根/日 vs 公式 8 根/日），分钟级公式输出按
# 索引对齐时整体前移——等于把后 N 根 bar 的信号全部提前触发（隐性未来函数）。
_LUNCH_PHANTOM_PERIODS = {"1m", "5m", "15m", "30m", "1h"}
_LUNCH_PHANTOM_TIME = "13:00"


def strip_lunch_phantom(raw: Optional[dict], period: str) -> Optional[dict]:
    """剔除 get_market_data(fill_data=True) 批量取数注入的午休幽灵 13:00 bar。

    raw: {field: pandas.DataFrame(index=时间戳, columns=股票代码)}。
    无 13:00（或非分钟周期，1d/1w/1mon 无此问题）时原样透传（对象同一，零拷贝）。
    """
    if not raw or period not in _LUNCH_PHANTOM_PERIODS:
        return raw
    out: Dict[str, pd.DataFrame] = {}
    changed = False
    for field, df in raw.items():
        if not isinstance(df, pd.DataFrame) or df.empty:
            out[field] = df
            continue
        mask = df.index.to_series().dt.strftime("%H:%M") != _LUNCH_PHANTOM_TIME
        cut = df.loc[mask]
        if cut.shape[0] != df.shape[0]:
            changed = True
            logger.debug("剔除 %s 午休幽灵 13:00 bar %d 根(field=%s)",
                         period, int(df.shape[0] - cut.shape[0]), field)
        else:
            cut = df
        out[field] = cut
    return out if changed else raw


def no_trade_bar_mask(
    opens: List, highs: List, lows: List, closes: List, volumes: List,
) -> List[bool]:
    """识别 ``fill_data=True`` 用上一根收盘补出的「无成交 bar」（停牌/上市前）。

    背景（2026-11-16 P0 核查）：``get_market_data(fill_data=True)`` 遇到停牌/未上市
    区间会用「上一根 bar 收盘」补行——OHLC 四价全等于前收、Volume=0，价格 >0，
    因此不会被「Open/Close<=0」的伪影过滤拦下。这类假 bar 一旦进入回测价格索引，
    停牌日照样成交、照估值、照推进日快照（假收益/假回撤/假换手）。

    判据（与审计口径一致，纯函数便于单测）：
      - ``Volume == 0`` 且四价完全相同（contains no trade）；
      - 且该价格等于**上一根有效 bar 收盘**（carry-forward，停牌中段），
        或无前收时等于**下一根有效 bar 收盘**（上市前回填）。
    真实一字板/低成交日的 Volume > 0，不会命中；指数行情（Volume 常为 0）
    不调用本函数（只在个股 klines 转换时使用）。

    返回与输入等长的布尔列表，True = 无成交 bar，应整行剔除。
    """
    n = len(closes)
    mask = [False] * n
    flat_vol0: List[bool] = []
    for i in range(n):
        o, h, l, c, v = opens[i], highs[i], lows[i], closes[i], volumes[i]
        try:
            is_flat = (
                o is not None and c is not None and o > 0
                and o == h and o == l and o == c
                and v is not None and v == 0
            )
        except TypeError:
            is_flat = False
        flat_vol0.append(bool(is_flat))

    prev_close = None
    for i in range(n):
        if flat_vol0[i] and prev_close is not None and closes[i] == prev_close:
            mask[i] = True
        if not flat_vol0[i] and closes[i] is not None and closes[i] > 0:
            prev_close = closes[i]

    next_close = None
    for i in range(n - 1, -1, -1):
        if flat_vol0[i] and not mask[i] and next_close is not None \
                and closes[i] == next_close:
            mask[i] = True
        if not flat_vol0[i] and not mask[i] and closes[i] is not None and closes[i] > 0:
            next_close = closes[i]
    return mask


class TQData:
    def __init__(self):
        # 最近一次 get_history_raw 因行情数据异常被跳过的股票代码。
        # 通达信偶发对个别股票返回非法/占位日期（如 '20040000'）会让批量
        # get_market_data 整批抛错；逐股兜底时把取不到的股票记在这里，
        # 供上层（build_klines/run_backtest）转成回测告警。
        self.skipped_stocks: List[str] = []

    def get_stock_pools(self) -> List[dict]:
        with get_tdx_lock():
            return self._get_pools()

    def get_pool_stocks(self, pool_code: str) -> List[dict]:
        with get_tdx_lock():
            return self._get_stocks(pool_code)

    def get_industry_list(self) -> List[dict]:
        """通达信二级行业（881xxx，共 128 个），归一化 [{"code","name"}]。

        list_type=1 时 get_sector_list 返回 [{"Code","Name"}] 字典。
        """
        with get_tdx_lock():
            raw = get_tq().get_sector_list(list_type=1) or []
            out: List[dict] = []
            for item in raw:
                if not isinstance(item, dict):
                    continue
                code = str(item.get("Code") or "")
                if code.startswith("881"):
                    out.append({"code": code,
                                "name": str(item.get("Name") or code)})
            return out

    def get_stock_industry(self, stock_code: str) -> Optional[dict]:
        """个股所属通达信二级行业（get_relation 中 BlockType=='行业' 的唯一块）。

        返回 {"code": "881002.SH", "name": "煤炭开采"}；无行业块返回 None。
        """
        with get_tdx_lock():
            blocks = get_tq().get_relation(stock_code) or []
            for b in blocks:
                if isinstance(b, dict) and b.get("BlockType") == "行业":
                    return {"code": b.get("BlockCode"),
                            "name": b.get("BlockName")}
            return None

    # --- TQ 1.3.1 轻量包装（试算/交易日历/涨跌停/自选股/退订/除权/批量） ---
    # 最薄透传：不包大 try/except，fail-open 由调用方负责；仅 SDK 打印型失败
    # 或测试契约要求的场景返回安全默认。

    def get_trading_dates(
        self, market: str = "SH", start: str = "", end: str = "",
        strict: bool = False,
    ) -> List[str]:
        """交易日历，归一化为 ["YYYYMMDD", ...] 字符串列表。

        探针实测（1.3.1）：market 传 'SH'（'SZ'/'1'/'0'/'' 均被 SDK 宽松接受，
        返回同样结果）。SDK 失败打印并返回 []，异常默认归一为空列表；
        strict=True 时异常原样 re-raise（REST 层据此区分失败与真空，
        query_calendar 消费保持默认非 strict 不变）。
        """
        try:
            with get_tdx_lock():
                raw = get_tq().get_trading_dates(
                    market=market, start_time=start, end_time=end) or []
            return [str(d).strip() for d in raw if str(d).strip()]
        except Exception:
            if strict:
                raise
            return []

    def get_pricevol(self, stocks: List[str]) -> dict:
        """股票价格/成交量快照：{code: {LastClose/Now/Volume/Zaf}}，薄透传。

        仅取 ``LastClose``（交易所前收）供涨跌停文案/基准使用；无涨跌停价字段
        （涨停价/跌停价走 ``get_more_info_batch`` 的 ZTPrice/DTPrice）。
        空列表短路不触 SDK。
        """
        if not stocks:
            return {}
        with get_tdx_lock():
            return get_tq().get_pricevol(list(stocks)) or {}

    def get_zdt_data(self, stocks: List[str]) -> dict:
        """涨跌停状态：{code: {ZDTStatusNow/ZDTStatusOri/FirstTimeZT/DT, ...}}。

        仅状态无价格，原样透传 SDK 的 Value，不做价格推断；空列表短路不触 SDK。
        """
        if not stocks:
            return {}
        with get_tdx_lock():
            return get_tq().get_zdt_data(list(stocks)) or {}

    def ensure_sector(self, block_code: str, block_name: str) -> dict:
        """创建自定义板块（已存在时 SDK 端不报错，返回带 ErrorId 的结果）。

        SDK create_sector 返回 JSON 字符串（失败 None），解析为 dict 供调用方判断。
        """
        with get_tdx_lock():
            raw = get_tq().create_sector(block_code=block_code, block_name=block_name)
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                return json.loads(raw)
            except ValueError:
                return {}
        return {}

    def delete_sector(self, block_code: str):
        """删除自定义板块（配合 send_user_block 的追加语义实现覆盖写）。

        薄透传：SDK delete_sector 返回 JSON 字符串或 dict（失败 None），原样
        返回不解析——结果处理（best-effort 忽略）由调用方负责。
        """
        with get_tdx_lock():
            return get_tq().delete_sector(block_code=block_code)

    def send_user_block(
        self, block_code: str, stocks: List[str], show: bool = False,
    ) -> dict:
        """添加自选股到板块（show=True 时客户端展示该板块）。"""
        with get_tdx_lock():
            return get_tq().send_user_block(
                block_code=block_code, stock_list=list(stocks), show=show) or {}

    def unsubscribe_bars(self, stocks: List[str]) -> None:
        """退订行情（unsubscribe_hq）。空列表直接返回不触 SDK——SDK 对空列表
        raise ValueError 并 close 连接，绝不能让它发生。"""
        if not stocks:
            return
        with get_tdx_lock():
            get_tq().unsubscribe_hq(list(stocks))

    def get_divid_factors(
        self, stock_code: str, start: str = "", end: str = "",
    ) -> pd.DataFrame:
        """除权除息数据；空代码短路返回空 DataFrame（SDK 同样返回空表）。"""
        if not stock_code:
            return pd.DataFrame()
        with get_tdx_lock():
            df = get_tq().get_divid_factors(stock_code, start_time=start, end_time=end)
        return df if isinstance(df, pd.DataFrame) else pd.DataFrame()

    def get_market_snapshot_batch(
        self, stocks: List[str], field_list: List[str],
        priority=None, timeout: Optional[float] = None,
    ) -> dict:
        """批量市场快照（备用透传，return_df=False 默认 dict）。

        ``priority`` / ``timeout`` 供保护窗分钟合成兜底使用（P3 + 短超时）：
        不传时行为与接入前逐字一致（默认 P1、默认 30s 超时）。
        """
        with get_tdx_lock(timeout=timeout, priority=priority):
            return get_tq().get_market_snapshot_batch(
                stock_list=list(stocks), field_list=list(field_list)) or {}

    def get_stock_info_batch(self, stocks: List[str], field_list: List[str]) -> dict:
        """批量证券基础信息（备用透传，return_df=False 默认 dict）。"""
        with get_tdx_lock():
            return get_tq().get_stock_info_batch(
                stock_list=list(stocks), field_list=list(field_list)) or {}

    def get_more_info_batch(self, stocks: List[str], field_list: List[str]) -> dict:
        """批量股票更多信息（备用透传，return_df=False 默认 dict）。"""
        with get_tdx_lock():
            return get_tq().get_more_info_batch(
                stock_list=list(stocks), field_list=list(field_list)) or {}

    # --- 条件选股取数（2026-11-24，A0-1）------------------------------------
    # 三个方法都只做「薄透传 + P2 分片」，不在这里做 PIT 截断、单位换算或缺失判定：
    # 财报必须由调用方按 announce_time ≤ 决策日逐只逐期切片，否则重述会泄漏未来信息。
    # 分片语义与 get_history_raw 一致：逐片持闸、片间放锁；任一片异常即整体抛出，
    # 不做「部分成功」的静默降级——财务少一片等于口径不全，必须失败可见。

    def _selection_chunk(self, level: int, n: int) -> int:
        """P2 且票数超阈值时返回分片大小，否则 0（不分片）。"""
        cfg = gate_config()
        try:
            chunk = int(cfg.get("p2_chunk_size") or 0)
        except (TypeError, ValueError):
            chunk = 0
        if level == P2 and cfg.get("enabled", True) and chunk > 0 and n > chunk:
            return chunk
        return 0

    def _selection_fetch(self, fetch, stocks, level: int, chunk: int) -> pd.DataFrame:
        """按片调用 ``fetch(part)`` 并纵向合并；空片跳过，全空返回空表。

        P2 每片额外套 ``tq_gate.p2_fetch_timeout_seconds``（默认 120s）总时限：
        财务/GP 取数同属 P2 后台重任务，DLL 卡死不返回时放弃等待并释放闸
        （见 ``_call_with_time_limit``）。
        """
        if chunk <= 0:
            with get_tdx_lock(priority=level):
                if level == P2:
                    df = _call_with_time_limit(
                        lambda: fetch(list(stocks)),
                        p2_fetch_timeout_seconds(gate_config()), "P2 选股取数")
                else:
                    df = fetch(list(stocks))
            return df if isinstance(df, pd.DataFrame) else pd.DataFrame()
        frames = []
        timeout = p2_fetch_timeout_seconds(gate_config())
        total = (len(stocks) + chunk - 1) // chunk
        for i in range(0, len(stocks), chunk):
            part = list(stocks[i:i + chunk])
            try:
                with get_tdx_lock(priority=P2):
                    df = _call_with_time_limit(
                        lambda part=part: fetch(part), timeout, "P2 选股分片")
            except Exception as exc:  # noqa: BLE001 — 原样上抛，只补分片诊断
                logger.error(
                    "P2 选股取数分片失败 %d/%d（代码 %s..%s，共 %d 只）：%s: %s",
                    i // chunk + 1, total, part[0], part[-1], len(part),
                    type(exc).__name__, str(exc)[:300])
                raise
            if isinstance(df, pd.DataFrame) and not df.empty:
                frames.append(df)
        if not frames:
            return pd.DataFrame()
        return frames[0] if len(frames) == 1 else pd.concat(frames, axis=0)

    @staticmethod
    def _as_frame(payload: Any) -> pd.DataFrame:
        """把单只票的 SDK 返回值统一成 DataFrame。

        手册数据样本里 ``get_gp_one_data`` / ``get_gpjy_value_by_date`` /
        ``get_financial_data_by_date`` 返回 ``{code: {字段: 值}}``（标量或等长
        列表），而 ``get_financial_data`` 返回 ``{code: DataFrame}``。旧实现只认
        DataFrame，会把 dict 载荷静默丢成空表。
        """
        if isinstance(payload, pd.DataFrame):
            return payload
        if not isinstance(payload, dict) or not payload:
            return pd.DataFrame()
        vals = list(payload.values())
        if all(not isinstance(v, (list, tuple, pd.Series)) for v in vals):
            return pd.DataFrame([payload])
        try:
            return pd.DataFrame(payload)
        except ValueError:
            return pd.DataFrame()

    @classmethod
    def _dict_frames(cls, data: Any) -> pd.DataFrame:
        """SDK 的 ``Dict[code, DataFrame|dict]`` → 带 Code 列的纵向表。"""
        if not isinstance(data, dict):
            return data if isinstance(data, pd.DataFrame) else pd.DataFrame()
        frames = []
        for code, payload in data.items():
            frame = cls._as_frame(payload)
            if frame.empty:
                continue
            part = frame.copy()
            part.columns = [str(c).strip() for c in part.columns]
            part.insert(0, "Code", code)
            frames.append(part)
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def get_financial_data(
        self, stocks: List[str], table_list: List[str],
        start_time: str = "", report_type: str = "tag_time", priority=None,
    ) -> pd.DataFrame:
        """批量财报序列（FN 字段 × 报告期）。

        手册（get_financial_data）只认 ``announce_time`` / ``tag_time`` 两个取值；
        默认 ``tag_time`` 按报告期返回全序列，结果同时带 tag_time / announce_time
        平行数组，PIT 截断由调用方完成（``announce_time <= as_of``）。
        """
        codes = [c for c in (stocks or []) if c]
        if not codes or not table_list:
            return pd.DataFrame()
        level = current_priority() if priority is None else parse_priority(priority)
        chunk = self._selection_chunk(level, len(codes))
        return self._selection_fetch(
            lambda part: self._dict_frames(get_tq().get_financial_data(
                stock_list=part, field_list=list(table_list),
                start_time=start_time, report_type=report_type)),
            codes, level, chunk)

    def get_gpjy_value_by_date(
        self, stocks: List[str], year: int, mmdd: str,
        table_list: List[str], priority=None,
    ) -> pd.DataFrame:
        """按「年 + 月日」定位取历史逐日指标（如 GP16 = 当日总市值，万元）。

        一次只取一天；跨日/跨年由调用方循环，本方法只负责单日批量 + P2 分片。
        """
        codes = [c for c in (stocks or []) if c]
        if not codes or not table_list:
            return pd.DataFrame()
        level = current_priority() if priority is None else parse_priority(priority)
        chunk = self._selection_chunk(level, len(codes))
        return self._selection_fetch(
            lambda part: self._dict_frames(get_tq().get_gpjy_value_by_date(
                stock_list=part, field_list=list(table_list),
                year=int(year), mmdd=int(mmdd))),
            codes, level, chunk)

    def get_gp_one_data(
        self, stocks: List[str], table_list: List[str], priority=None,
    ) -> pd.DataFrame:
        """批量一致预期（GO 字段）。只有 T/T+1/T+2 三个时点，没有历史序列。"""
        codes = [c for c in (stocks or []) if c]
        if not codes or not table_list:
            return pd.DataFrame()
        level = current_priority() if priority is None else parse_priority(priority)
        chunk = self._selection_chunk(level, len(codes))
        return self._selection_fetch(
            lambda part: self._dict_frames(get_tq().get_gp_one_data(
                stock_list=part, field_list=list(table_list))),
            codes, level, chunk)

    def get_financial_data_by_date(
        self, stocks: List[str], table_list: List[str],
        year: int = 0, mmdd: int = 0, priority=None,
    ) -> pd.DataFrame:
        """按指定日期取专业财务（FN）；与 get_financial_data 同 P2 分片语义。

        手册语义：year=mmdd=0 取最新；year=0 且 mmdd<300 表示向前推 mmdd 期；
        mmdd=0 且 year 为数字表示向前推 year 年同期。
        """
        codes = [c for c in (stocks or []) if c]
        if not codes or not table_list:
            return pd.DataFrame()
        level = current_priority() if priority is None else parse_priority(priority)
        chunk = self._selection_chunk(level, len(codes))
        return self._selection_fetch(
            lambda part: self._dict_frames(get_tq().get_financial_data_by_date(
                stock_list=part, field_list=list(table_list),
                year=int(year), mmdd=int(mmdd))),
            codes, level, chunk)

    def get_gpjy_value(
        self, stocks: List[str], table_list: List[str],
        start_time: str = "", end_time: str = "", priority=None,
    ) -> pd.DataFrame:
        """按时间段取股票逐日指标（GP 序列）；与 get_gpjy_value_by_date 同 P2 语义。"""
        codes = [c for c in (stocks or []) if c]
        if not codes or not table_list:
            return pd.DataFrame()
        level = current_priority() if priority is None else parse_priority(priority)
        chunk = self._selection_chunk(level, len(codes))
        return self._selection_fetch(
            lambda part: self._dict_frames(get_tq().get_gpjy_value(
                stock_list=part, field_list=list(table_list),
                start_time=start_time, end_time=end_time)),
            codes, level, chunk)

    def get_history(
        self, stocks: List[str], periods: List[str],
        start: str = "", end: str = "",
        dividend_type: str = DEFAULT_DIVIDEND_TYPE, count: int = 100,
    ) -> Dict[str, Dict[str, pl.DataFrame]]:
        with get_tdx_lock():
            return self._load_history(stocks, periods, start, end, dividend_type, count)

    def get_history_raw(
        self, stocks: List[str], periods: List[str],
        start: str = "", end: str = "",
        dividend_type: str = DEFAULT_DIVIDEND_TYPE, count: int = 100,
        priority=None,
    ) -> Dict[str, dict]:
        """取原始 TQ 行情（未经转换），按周期分组：{period: {field: pandas.DataFrame}}。

        field ∈ Open/High/Low/Close/Volume/Amount，DataFrame.index=时间戳，columns=股票代码。
        一次调用 = 单周期多股票。转换由调用方（_convert_market_data）负责，便于单测。

        取数计划 = 「股票分片 × 周期 × 时间段」三元组的笛卡尔积，每个三元组一次独立
        加锁/放锁，片间 P0 实盘调用可插队：

        - **股票分片**：P2 且票数超 ``tq_gate.p2_chunk_size``（默认 60）时按票分片，
          片间按列（股票）合并——避免一次 ``count=-1`` 全量取数长时间独占通道
          （2026-11-19 实测 >2 分钟）。分钟周期在此基础上再按「单片目标 bar 数」
          收紧（:func:`minute_stock_chunk`，1m 默认 20 只/片）。
        - **时间段**：``_SEGMENTED_PERIODS`` 里的分钟周期按**自然周**切段
          （:func:`week_segments`），段间释放闸、段间按行（时间）合并。分钟级
          数据量 ∝ 时间跨度 × 股票数：2026-12-25 实测 60 只 × 1 个自然月 1m 单片
          仍要 21–39s（208–387µs/根）→ 改为「自然周 × 更小股票分片」，单片回到
          数秒级（推算见 :func:`minute_stock_chunk`）。

        P2/P3 的每个「股票分片 × 周期 × 时间段」各套一次
        ``tq_gate.p2_fetch_timeout_seconds``（默认 120s）Python 侧总时限：DLL 卡死
        不返回时放弃等待并释放闸，抛 :class:`TdxFetchTimeout`（见
        :func:`_call_with_time_limit`）。

        **两种合并语义不可混用**：同一批股票的相邻时间段按**行**（时间轴）合并
        （:func:`merge_time_axis`）；同一时间段的不同股票分片按**列**（股票）合并
        （:func:`merge_stock_axis`）。把后者送进前者会按时间索引去重、整列丢掉先前
        的股票（2026-12-25 回测#2：请求 1929 只只落 9 只）。收尾用
        :meth:`_audit_fetch_completeness` 校验列完整性。
        """
        level = current_priority() if priority is None else parse_priority(priority)
        cfg = gate_config()
        try:
            chunk = int(cfg.get("p2_chunk_size") or 0)
        except (TypeError, ValueError):
            chunk = 0

        def _stock_groups(period: str) -> List[List[str]]:
            """该周期的股票分片（P2 才分片；分钟周期额外按目标 bar 数收紧）。"""
            size = minute_stock_chunk(period, chunk) \
                if period in _SEGMENTED_PERIODS else chunk
            if not (level == P2 and cfg.get("enabled", True) and size > 0
                    and len(stocks) > size):
                return [list(stocks)]
            return [list(stocks[i:i + size]) for i in range(0, len(stocks), size)]

        if level == P2:
            timeout, what = p2_fetch_timeout_seconds(cfg), "P2 行情分片"
        elif level == P3:
            timeout, what = p2_fetch_timeout_seconds(cfg), "P3 分钟兜底"
        else:
            timeout, what = 0.0, ""
        merged: Dict[str, dict] = {}
        skipped: List[str] = []
        unit_seconds: List[float] = []
        # 断点续跑检查点：只在 P2/P3 + 显式区间的每个成功单元后增量落盘。
        # 中途 DLL 卡死/超时抛错时，已取到的分片已留存，重跑只补剩余股票。
        resume_cache = default_cache() if (level in (P2, P3) and start and end) else None
        if resume_cache is not None and not resume_cache.resume_enabled:
            resume_cache = None
        seen_codes: set = set()        # 单元响应里**有有效数据**的股票列
        seen_columns: set = set()      # 单元响应的列名（含全 NaN 空壳列）
        for period in periods:
            groups = _stock_groups(period)
            unit_what = ("P2 行情分片" if len(groups) > 1 else "P2 批量行情") \
                if level == P2 else what
            period_fields: Dict[str, dict] = {}
            for part in groups:
                # 分片内部：同一批股票、不同时间段 → 按时间轴（行）合并
                part_fields: Dict[str, dict] = {}
                for seg_start, seg_end in self._segments(period, start, end):
                    began = time.monotonic()
                    with get_tdx_lock(priority=level):
                        def load(period=period, seg_start=seg_start,
                                 seg_end=seg_end, part=part):
                            return self._load_history_raw(
                                part, [period], seg_start, seg_end,
                                dividend_type, count)
                        one = _call_with_time_limit(load, timeout, unit_what) \
                            if timeout > 0 else load()
                    elapsed = time.monotonic() - began
                    unit_seconds.append(elapsed)
                    one_period = (one or {}).get(period)
                    unit_columns = _column_codes(one_period)
                    seen_columns |= unit_columns
                    # df.count() 是 C 级非空计数（无 notna() 布尔矩阵），每单元累加，
                    # 用于区分「单元有数据却被合并 NaN 化」与「TQ 返回全空列」。
                    seen_codes |= _frame_codes(one_period)
                    self._log_unit(level, period, seg_start, seg_end, len(part),
                                   elapsed, timeout, len(unit_columns))
                    skipped.extend(self.skipped_stocks)
                    if resume_cache is not None:
                        try:
                            resume_cache.store_period(
                                (one or {}).get(period), part, period,
                                seg_start, seg_end, str(dividend_type))
                        except Exception:  # noqa: BLE001 — 检查点失败绝不中断取数
                            logger.warning(
                                "[tq-fetch] 断点检查点落盘失败 %s %s %s~%s（%d 只）",
                                period, level, seg_start, seg_end, len(part),
                                exc_info=True)
                    for p, fields in (one or {}).items():
                        merge_time_axis(part_fields.setdefault(p, {}), fields or {})
                # 分片之间：同一时间段、不同股票 → 按列（股票）合并。
                # 这里绝不能退回 merge_time_axis：分片的股票列不同，按时间索引
                # 去重会把先前的股票整列丢掉（2026-12-25 回测#2 只剩 9/1929）。
                for p, fields in part_fields.items():
                    merge_stock_axis(period_fields.setdefault(p, {}), fields)
            for p, fields in period_fields.items():
                merge_stock_axis(merged.setdefault(p, {}), fields)
        self.skipped_stocks = skipped
        # 合并后一次统计有效数据列（C 级 count）。
        actual_codes: set = set()
        for _fields in merged.values():
            actual_codes |= _frame_codes(_fields)
        # 1) 先拦「真·合并丢数据」：单元里有有效数据、合并后却没了 → 合并口径错，硬停。
        self._assert_no_merge_loss(
            level, periods, stocks, actual_codes, seen_codes, skipped=skipped)
        # 2) 大面积未取到有效数据（通道争用/残缺）→ 只对缺失代码补取一次；
        #    真丢列与结构性停牌都已排除，补取失败也不中断主结果。
        actual_codes = self._retry_missing_codes(
            level, periods, stocks, actual_codes,
            merged, start, end, dividend_type, count, timeout, what, skipped)
        # 3) 最终软告警：剩余缺失按既有「逐股跳过」契约放行，由回测入口闸兜底。
        self._audit_fetch_completeness(
            level, periods, stocks, actual_codes, seen_codes,
            multi_unit=len(unit_seconds) > 1, skipped=skipped,
            seen_columns=seen_columns, check_hard=False)
        self._log_fetch_summary(level, periods, len(stocks), unit_seconds,
                                len(actual_codes))
        return merged

    @staticmethod
    def _assert_no_merge_loss(
        level, periods: List[str], stocks: List[str], actual: set, seen: set,
        skipped: Optional[List[str]] = None,
    ) -> None:
        """真·合并丢数据门禁：单元响应里有有效数据、合并后却无有效数据 → ERROR + 抛错。

        ``seen`` 是各单元**有有效数据**的列并集；「单元本来返回的就是全 NaN 列」
        （停牌/退市/通道残缺）不进入 ``seen``，不会误报为合并口径错误。
        """
        requested = {str(c) for c in (stocks or [])}
        if not requested:
            return
        lost = seen - actual - {str(c) for c in (skipped or [])}
        if not lost:
            return
        sample = "、".join(sorted(lost)[:10])
        logger.error(
            "[tq-fetch] 分片合并丢数据：%s periods=%s 请求=%d 落盘=%d 丢失=%d"
            " 样例=%s（合并口径错误，必须先修合并再取数）",
            PRIORITY_NAMES.get(level, level), ",".join(periods),
            len(requested), len(actual), len(lost), sample)
        raise TdxFetchIncompleteError(
            "行情分片合并后股票数不一致（请求 %d 只，落盘 %d 只，丢失 %d 只，"
            "样例：%s）：分片结果被按时间轴去重会把先到的股票整列置空，"
            "已中止本轮取数" % (len(requested), len(actual), len(lost), sample))

    @staticmethod
    def _audit_fetch_completeness(
        level, periods: List[str], stocks: List[str], actual: set, seen: set,
        multi_unit: bool, skipped: Optional[List[str]] = None,
        seen_columns: Optional[set] = None, check_hard: bool = True,
    ) -> None:
        """分片取数收尾校验：区分「合并丢数据」（硬错）与「未取到有效数据」（告警）。

        1. 硬错：``seen - actual - skipped`` 非空 = 某代码在单元响应里有有效数据、
           合并后却没有（按时间轴误合并把整列 NaN 化）→ 合并口径错误，抛
           :class:`TdxFetchIncompleteError`。
        2. 软告警：``请求 - actual`` 非空（且多单元）= 未取到有效数据，细分为
           「列存在但全 NaN」（停牌/退市/通道争用残缺）与「完全未返回」；
           按既有「逐股跳过」契约放行，大面积缺失由回测入口 90% 完整性闸拦下。
        """
        requested = {str(c) for c in (stocks or [])}
        if not requested:
            return
        if check_hard:
            TQData._assert_no_merge_loss(
                level, periods, stocks, actual, seen, skipped=skipped)
        missing = requested - actual
        if multi_unit and missing:
            columns = seen if seen_columns is None else (seen_columns | seen)
            blank = missing & columns
            absent = missing - columns
            logger.error(
                "[tq-fetch] 股票列不全：%s periods=%s 请求=%d 落盘=%d 缺失=%d"
                "（列存在但无有效数据=%d / 完全未返回=%d）样例=%s"
                "（按既有口径跳过，大面积缺失由回测入口完整性闸拦截）",
                PRIORITY_NAMES.get(level, level), ",".join(periods),
                len(requested), len(actual), len(missing),
                len(blank), len(absent), "、".join(sorted(missing)[:10]))

    def _retry_missing_codes(
        self, level, periods: List[str], stocks: List[str], actual: set,
        merged: Dict[str, dict], start: str, end: str,
        dividend_type: int, count: int, timeout: float, what: str,
        skipped: Optional[List[str]] = None,
    ) -> set:
        """大面积未取到有效数据时，对缺失股票做**一次**定向补取。

        只针对 P2 且有显式区间的大面积缺失（≥10 只且 ≥5%），按 ``p2_chunk_size``
        分片补取，等闸上限 5s、单段时限 30s，不递归。捕获所有通道异常只告警，
        绝不破坏主取数结果（通道仍被占死时直接降级）。
        """
        requested = {str(c) for c in (stocks or [])}
        missing = sorted(requested - actual - {str(c) for c in (skipped or [])})
        if level != P2 or not (start and end) or len(missing) < 2 \
                or len(missing) / max(1, len(requested)) < 0.05 or not periods:
            return actual
        try:
            cfg = gate_config()
            chunk = max(1, int(cfg.get("p2_chunk_size") or 50))
        except (TypeError, ValueError):
            chunk = 50
        budget = min(timeout if timeout > 0 else 30.0, 30.0)
        t0 = time.monotonic()
        recovered: set = set()
        groups = [missing[i:i + chunk] for i in range(0, len(missing), chunk)]
        for part in groups:
            began = time.monotonic()
            try:
                with get_tdx_lock(priority=level, timeout=5.0):
                    def load(part=part):
                        return self._load_history_raw(
                            part, periods, start, end, dividend_type, count)
                    one = _call_with_time_limit(load, budget, "P2 缺失补取")
            except Exception as e:  # noqa: BLE001 — 补取属尽力而为，不得中断回测
                logger.warning(
                    "[tq-fetch] 缺失补取失败（%d 只，%.1fs）：%s",
                    len(part), time.monotonic() - began, e)
                continue
            for p, period_fields in (one or {}).items():
                target = merged.setdefault(p, {})
                for field, df in (period_fields or {}).items():
                    prev = target.get(field)
                    if isinstance(prev, pd.DataFrame) and isinstance(df, pd.DataFrame):
                        overlap = [c for c in df.columns if c in prev.columns]
                        extra = [c for c in df.columns if c not in prev.columns]
                        # 同列用补取值替换主取数的全 NaN 旧列，保持原列序、不生重复列
                        replaced = prev.copy()
                        for c in overlap:
                            replaced[c] = df[c]
                        target[field] = pd.concat([replaced, df[extra]], axis=1) \
                            if extra else replaced
                    elif df is None:
                        target.setdefault(field, None)
                    else:
                        target[field] = df
                recovered |= _frame_codes(period_fields)
        if recovered:
            logger.info(
                "[tq-fetch] 缺失补取：缺失=%d 救回=%d periods=%s 耗时=%.1fs",
                len(missing), len(recovered), ",".join(periods),
                time.monotonic() - t0)
        else:
            logger.warning(
                "[tq-fetch] 缺失补取：缺失=%d 救回=0 periods=%s（按既有口径跳过）",
                len(missing), ",".join(periods))
        return actual | recovered

    @staticmethod
    def _segments(period: str, start: str, end: str) -> List[Tuple[str, str]]:
        """该周期的取数时间段列表：分钟周期按自然周切段，其余原样单段。"""
        if period not in _SEGMENTED_PERIODS:
            return [(start, end)]
        first, last = _parse_ymd(start), _parse_ymd(end)
        if first is None or last is None or last < first:
            return [(start, end)]   # 无区间（count 语义）→ 不分段
        return [(a.strftime(_YMD_FMT), b.strftime(_YMD_FMT))
                for a, b in week_segments(first, last)]

    @staticmethod
    def _log_unit(level, period: str, seg_start: str, seg_end: str,
                  stock_count: int, elapsed: float, budget: float,
                  actual_count: Optional[int] = None) -> None:
        """单个「股票分片 × 周期 × 时间段」的耗时与列数。

        ``股票=`` 是**该单元实际返回的股票列数**，``请求=`` 是该单元请求的股票数
        （两者不等 = 该单元有股票没取到，原日志只打请求数会掩盖缺失）。

        分钟周期单元数可达数百（500 只 × 30 周 × 多个周期），逐单元打 INFO 会
        淹没日志；因此只在**耗时超过总时限 60%**（距超时最近的高危信号）时打
        WARNING，其余留 DEBUG。整轮画像仍由 :meth:`_log_fetch_summary` 的 INFO
        （单段 p50/max/合计）给出，可据此判断慢在哪一段/哪个周期。
        """
        got = stock_count if actual_count is None else actual_count
        if budget > 0 and elapsed > 0.6 * budget:
            logger.warning(
                "[tq-fetch] 慢单元 %s period=%s 窗口=%s~%s 股票=%d 请求=%d"
                " 耗时=%.2fs（总时限 %.0fs 的 60%% 以上）",
                PRIORITY_NAMES.get(level, level), period, seg_start, seg_end,
                got, stock_count, elapsed, budget)
        else:
            logger.debug(
                "[tq-fetch] %s period=%s 窗口=%s~%s 股票=%d 请求=%d 耗时=%.2fs",
                PRIORITY_NAMES.get(level, level), period, seg_start, seg_end,
                got, stock_count, elapsed)

    @staticmethod
    def _log_fetch_summary(level, periods, stock_count, unit_seconds,
                           got_count: Optional[int] = None) -> None:
        """一次取数完成后的耗时画像（p50/max/合计），供实测核对单片是否秒级。

        ``股票=`` 是**合并后实际落盘的股票列数**，``请求=`` 是入参股票数：
        2026-12-25 回测#2 的日志只打请求数（1929），掩盖了实际只落 9 只的截断。

        只对 P2/P3 重取数打日志：P0/P1 是热路径（行情轮询、快照、自选同步），
        每个来回打一条会淹没日志。
        """
        if not unit_seconds or level not in (P2, P3):
            return
        ordered = sorted(unit_seconds)
        p50, slowest = ordered[len(ordered) // 2], ordered[-1]
        logger.info(
            "[tq-fetch] %s 取数完成：periods=%s 股票=%d 请求=%d 片/段=%d "
            "单段 p50=%.1fs max=%.1fs 合计=%.1fs",
            PRIORITY_NAMES.get(level, level), ",".join(periods),
            stock_count if got_count is None else got_count, stock_count,
            len(ordered), p50, slowest, sum(ordered))
        # 外部争锁诊断：大多数片秒级、个别片突发长耗时，是同机另一进程直连
        # 通达信 DLL 的典型形态。P2 是进程内闸，管不到外部本地脚本，必须靠
        # 流程约束（回测期间不并行跑大批 P2 脚本）避免。
        if len(ordered) >= 4 and slowest > max(8.0, 4.0 * max(p50, 0.1)):
            logger.warning(
                "[tq-fetch] 单段长尾（max=%.1fs vs p50=%.1fs）：疑似同机其它进程"
                "并行访问通达信通道（本地脚本/第二个后端）。P2 为进程内闸，"
                "无法约束外部进程；回测期间请勿并行跑大批 P2 取数。"
                "可查 GET /api/system/tdx-gate 的 channel_hold 与 p0_timeouts_last_hour",
                slowest, p50)

    def subscribe_bars(
        self, stocks: List[str], periods: List[str],
        callback: Callable,
    ) -> None:
        with get_tdx_lock():
            self._subscribe(stocks, periods, callback)

    def get_all_stocks(self, market: str = "5") -> List[str]:
        tq = get_tq()
        # tqcenter 非线程安全：与回测 worker 其它 SDK 调用同锁串行。
        with get_tdx_lock():
            return tq.get_stock_list(market) or []

    # --- TDX 底层调用 ---
    def _get_pools(self) -> List[dict]:
        """通达信用户自定义板块，归一化为 [{"code","name"}]。

        SDK get_user_sector() 返回 [{"Code","Name"}]（大写首字母）。
        v1 曾用 get_sector_list（系统板块，587 个，非用户板块）且把 dict 当 str → 线上炸。
        """
        # 调用方（get_stock_pools）已持 get_tdx_lock()。此处不能再取——
        # _tdx_lock 是非重入 threading.Lock，同线程重入即自死锁（股票池接口整路卡死，
        # 且锁永不释放会连带阻塞回测/实盘所有 TQ 调用）。私有 _load_history 等
        # 同口径均假设调用方持锁。
        tq = get_tq()
        sectors = tq.get_user_sector() or []
        return [{"code": s["Code"], "name": s["Name"]} for s in sectors]

    def _get_stocks(self, pool_code: str) -> List[dict]:
        """板块成分股，归一化为 [{"stock_code","stock_name"}]。

        SDK get_stock_list_in_sector(code, block_type=1, list_type=1) 返回
        [{"Code","Name"}]。必须传板块 Code（如 TQCS），传 Name 返回空。
        """
        # 同上：调用方（get_pool_stocks）已持锁，此处不可重入取锁。
        tq = get_tq()
        stocks = tq.get_stock_list_in_sector(
            pool_code, block_type=1, list_type=1) or []
        return [
            {"stock_code": s["Code"], "stock_name": s["Name"]}
            for s in stocks
        ]

    def _load_history(
        self, stocks, periods, start="", end="",
        dividend_type=DEFAULT_DIVIDEND_TYPE, count=100,
    ) -> Dict[str, Dict[str, pl.DataFrame]]:
        tq = get_tq()
        result = {}
        for period in periods:
            df = tq.get_market_data(
                field_list=["Open", "High", "Low", "Close", "Volume", "Amount"],
                stock_list=stocks,
                period=period,
                start_time=start,
                end_time=end,
                count=count,
                dividend_type=dividend_type,
                fill_data=True,
            )
            if df is not None:
                df = strip_lunch_phantom(df, period)
                for code in stocks:
                    if code not in result:
                        result[code] = {}
                    try:
                        series = {}
                        for col in ["Open", "High", "Low", "Close", "Volume", "Amount"]:
                            if col in df and code in df[col].columns:
                                series[col] = df[col][code]
                        if series:
                            # 无成交 bar（fill_data 补出的停牌/上市前假行）整行剔除：
                            # 见 no_trade_bar_mask 的判据与依据。
                            frame = pl.DataFrame(series)
                            if "Volume" in series:
                                mask = no_trade_bar_mask(
                                    series["Open"].to_list(),
                                    series["High"].to_list(),
                                    series["Low"].to_list(),
                                    series["Close"].to_list(),
                                    series["Volume"].to_list(),
                                )
                                if any(mask):
                                    frame = frame.filter(
                                        pl.Series([not m for m in mask]))
                            result[code][period] = frame
                    except Exception as e:
                        # 静默丢弃会让回测/试算少一只股票且不可复现——异常必须可见。
                        logger.warning(
                            "跳过行情构建失败股票 %s(period=%s)：%s", code, period, e)
        return result

    def _load_history_raw(
        self, stocks, periods, start="", end="",
        dividend_type=DEFAULT_DIVIDEND_TYPE, count=100,
    ) -> Dict[str, dict]:
        """原始 TQ 行情按周期分组：{period: raw_dict}。raw_dict 即 tq.get_market_data 返回值。

        批量调用若抛异常（通达信偶发返回非法日期，如 '20040000'），退化为逐只
        拉取并跳过取不到的股票，避免个别坏数据导致整单回测失败。被跳过的股票
        记录在 self.skipped_stocks。
        """
        tq = get_tq()
        self.skipped_stocks = []
        result: Dict[str, dict] = {}
        for period in periods:
            try:
                df = tq.get_market_data(
                    field_list=_FIELDS,
                    stock_list=stocks,
                    period=period,
                    start_time=start,
                    end_time=end,
                    count=count,
                    dividend_type=dividend_type,
                    fill_data=True,
                )
            except Exception as e:
                # 连接/初始化失败必须原样上抛：逐股兜底对通道故障无意义，只会
                # 让 500 只逐只 sleep 重试空转数百秒，最终空表被上层误译成
                # 「请检查股票池/日期」。只有个别坏数据（非法日期等）才逐股兜底。
                if _is_connection_error(e):
                    if isinstance(e, TDXConnectionError):
                        raise
                    raise TDXConnectionError(
                        f"通达信行情通道不可用（{e}）。请确认通达信已启动并登录"
                        f"行情后重试；这不是股票池或日期问题。"
                    ) from e
                logger.warning(
                    "get_market_data 批量拉取失败(period=%s)，逐股兜底：%s", period, e)
                df = self._fetch_per_stock(
                    tq, stocks, period, start, end, dividend_type, count)
            if df is not None:
                result[period] = strip_lunch_phantom(df, period)
        return result

    def _fetch_per_stock(
        self, tq, stocks, period, start, end, dividend_type, count,
    ) -> Optional[dict]:
        """批量失败时逐只拉取，合并为与批量同构的 {field: DataFrame(index=time, columns=stocks)}。

        抛异常的股票记入 self.skipped_stocks 并跳过；全部失败返回 None。
        """
        collected: Dict[str, List[pd.DataFrame]] = {}
        for code in stocks:
            try:
                one = tq.get_market_data(
                    field_list=_FIELDS,
                    stock_list=[code],
                    period=period,
                    start_time=start,
                    end_time=end,
                    count=count,
                    dividend_type=dividend_type,
                    fill_data=True,
                )
            except Exception as e:
                # 通道中途故障（如通达信重启）：不能逐只吞掉继续空转，立即上抛。
                if _is_connection_error(e):
                    if isinstance(e, TDXConnectionError):
                        raise
                    raise TDXConnectionError(
                        f"通达信行情通道不可用（{e}）。请确认通达信已启动并登录"
                        f"行情后重试；这不是股票池或日期问题。"
                    ) from e
                self.skipped_stocks.append(code)
                logger.warning("跳过行情异常股票 %s(period=%s)：%s", code, period, e)
                continue
            if not isinstance(one, dict):
                continue
            for field in _FIELDS:
                sdf = one.get(field)
                if isinstance(sdf, pd.DataFrame) and sdf.shape[1] > 0:
                    collected.setdefault(field, []).append(sdf)
        if not collected:
            return None
        return {
            field: (dfs[0] if len(dfs) == 1 else pd.concat(dfs, axis=1))
            for field, dfs in collected.items()
        }

    def _subscribe(self, stocks, periods, callback):
        tq = get_tq()
        tq.subscribe_hq(stock_list=stocks, callback=callback)
