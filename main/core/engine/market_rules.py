"""市场交易规则（回测/实盘共用）。

涨跌停幅度口径回测与实盘必须一致：回测 Portfolio 的涨跌停延后判定与实盘
TdxTqDispatcher 的下单前置校验共用同一函数，避免两处口径漂移。

组合交易时段（trading_session）闸同属两端口径：回测按 bar 时间、实盘按
墙钟判定，允许窗口在此统一定义（market_rules 与涨跌停幅度同级的共享规则）。
"""
from bisect import bisect_right
from datetime import date, time as dtime, timedelta
from decimal import Decimal
from typing import Optional
import logging
import threading

from .price_limit import (
    BOARD_BOND,
    BOARD_LIMIT_RATIOS,
    LimitRule,
    resolve_limit_rule,
)

logger = logging.getLogger(__name__)


def is_tradable_price(value) -> bool:
    """价格能否参与「金额 ÷ 价格 ÷ 每手」整手换算：可解析、有限且 > 0。

    脏数据（NaN/Inf/0/负价/非数值）会让 ``int(amount / price / lot)`` 抛
    ZeroDivisionError/ValueError 或算出负股数，把整轮回测/实盘带崩。调用方据此
    拒绝该单/该票（记事件或日志），把「静默崩溃」变成「明确跳过」。
    """
    if value is None or isinstance(value, bool):
        return False
    try:
        price = value if isinstance(value, Decimal) else Decimal(str(value))
    except (ArithmeticError, ValueError, TypeError):
        return False
    return price.is_finite() and price > 0

#: resolve_limit_rule 给出「无可靠幅度」（ETF/转债/未知/新股窗口）时的回测兜底幅度。
#: 回测没有柜台兜底，必须有一个有限幅度才能判定涨跌停；保持旧口径 10%（宁宽勿错），
#: 不引入「跳过校验」的行为反转。
_FALLBACK_LIMIT_RATIO = Decimal("0.10")

# 证券名称缺失（无法识别 ST）时按板块默认幅度推断的告警去重集合：同一 code
# 每进程只告警一次，避免回测逐 bar / 实盘逐单刷屏。判定结果不变（fail-open
# 方向：主板 ST 推成 10% 偏宽，仍由柜台 5% 兜底），只补可观测性。
_name_unknown_warned: set = set()
_name_unknown_lock = threading.Lock()


def _warn_name_unknown(stock_code: str) -> None:
    if stock_code in _name_unknown_warned:
        return
    with _name_unknown_lock:
        if stock_code in _name_unknown_warned:
            return
        _name_unknown_warned.add(stock_code)
    logger.warning(
        "涨跌停幅度按板块默认推断：%s 证券名称缺失，无法识别 ST（主板 ST 实为 5%%），"
        "该幅度为 fail-open 估计，超限委托仍由柜台拒绝", stock_code,
    )


def limit_rule_for(
    stock_code: str,
    *,
    name: Optional[str] = None,
    listed_bars: Optional[int] = None,
    earliest_bar_date: Optional[date] = None,
    today: Optional[date] = None,
) -> LimitRule:
    """回测/桥兜底用的「有限幅度」涨跌停规则：**复用实盘同一份 resolve_limit_rule**。

    实盘 tdx/ths 通道用 ``resolve_limit_rule`` 推导（ETF/转债/新股窗口 fail-open）；
    回测没有柜台兜底，``ratio=None`` 时回落到板块常规幅度（``BOARD_LIMIT_RATIOS``，
    无档位板块回落 10%），保证「同一只票、同一份规则」——ST 5%、创业板/科创板 20%、
    北交所 30% 与实盘逐值一致。``source`` 追加 ``_board_fallback`` 便于区分「确定档位」
    与「兜底档位」。

    回测无可靠上市日期数据，``listed_bars``/``earliest_bar_date`` 默认不传 →
    新股窗口不生效（按板块兜底，偏保守，不会误放行）。
    """
    rule = resolve_limit_rule(
        stock_code, name=name, listed_bars=listed_bars,
        earliest_bar_date=earliest_bar_date, today=today,
    )
    # 名称缺失 → 无法识别 ST，resolve 走 board_default_name_unknown（偏宽）。
    # 判定结果不变，只补一条每 code 每进程一次的可观测性告警（修复 7）。
    if name is None and "name_unknown" in rule.source:
        _warn_name_unknown(stock_code)
    if rule.ratio is not None:
        return rule
    # 可转债（2026-11-16 B2）：沪深可转债自 2022-08-01 起统一 ±20%（旧口径回落
    # 10% → 涨停买入/跌停卖出被误判为「未越板」而成交，等于在板上追价成交）。
    # 代码前缀判档（price_limit.board_for 的 _BOND_PREFIXES）是确定信息，不依赖
    # 历史数据。已知限制（不硬做，报告中标注）：
    #   1) 转债**上市首日**的 -43.3%/+57.3% 特例未建模（按 20% 推偏窄，首日大幅
    #      单会被延后而非误成交，fail-safe 方向）；2) 名称含 ST 的历史时点无法回溯
    #      ——回测用「当前名称」判 ST，历史某段若为 ST 而当前不是，会按板块默认
    #      幅度（主板 10%）推宽，属已知偏差。
    if rule.board == BOARD_BOND:
        return LimitRule(
            ratio=Decimal("0.20"), unlimited=False, board=rule.board,
            source="%s_bond_default_20pct" % rule.source, confidence="low")
    ratio = BOARD_LIMIT_RATIOS.get(rule.board, _FALLBACK_LIMIT_RATIO)
    return LimitRule(
        ratio=ratio,
        unlimited=False,
        board=rule.board,
        source="%s_board_fallback" % rule.source,
        confidence="low",
    )


def exchange_dir_for_code(code) -> Optional[str]:
    """6 位代码 → 通达信 vipdoc 交易所目录名（``sh``/``sz``/``bj``）；未知 → None。

    唯一口径（2026-12-23 修复）：北交所新股段 **92xxxx**（920270 等）必须落
    ``bj``。此前多处按「首位 9 → sh」判断，920xxx 因此去 ``sh/minline`` 找
    ``sh920270.lc1``，而文件实际是 ``bj/minline/bj920270.lc1``——结果不是
    报错，而是**分钟数据静默缺失**（回测退化为无日内数据、实盘回落快照），
    极难察觉。900xxx（沪 B）仍归 sh，故只改判 **92 开头**，与
    ``price_limit`` 的板块判据（4xxxxx/8xxxxx/92xxxx = 北交所）同源。
    """
    digits = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(digits) != 6:
        return None
    if digits.startswith("92") or digits[0] in ("4", "8"):
        return "bj"
    if digits[0] in ("6", "9"):
        return "sh"
    if digits[0] in ("0", "3"):
        return "sz"
    return None


def limit_ratio_for(
    stock_code: str,
    *,
    name: Optional[str] = None,
    listed_bars: Optional[int] = None,
    earliest_bar_date: Optional[date] = None,
    today: Optional[date] = None,
) -> Decimal:
    """涨跌停幅度（Decimal）：``limit_rule_for`` 的比例部分。"""
    return limit_rule_for(
        stock_code, name=name, listed_bars=listed_bars,
        earliest_bar_date=earliest_bar_date, today=today,
    ).ratio


def _limit_ratio_for(stock_code: str) -> Decimal:
    """兼容旧入口（无名称/上市信息）：等价于板块常规幅度。

    保留此函数是为了不破坏既有 import（回测 re-export、HTTP 桥兜底），
    新代码请用 ``limit_ratio_for``/``limit_rule_for`` 以便传入名称识别 ST。
    """
    return limit_ratio_for(stock_code)


def tick_size(stock_code: str) -> Decimal:
    """最小报价单位（撤单追价重下用，批次1 3a）：ETF 0.001，其余 0.01。

    ETF 代码前缀：沪 5 开头（51x/56x/58x 等）、深 1 开头（15x/16x 等）；
    其余（沪 6 / 深 0、3 / 北 4、8）按 0.01。
    """
    prefix = stock_code.split(".")[0]
    if prefix.startswith(("5", "1")):
        return Decimal("0.001")
    return Decimal("0.01")


# trading_session（组合表字段，full/am/pm）允许时段（上海时间，含端点）：
# am=09:30–11:30（早盘）、pm=13:00–15:00（午盘）、full=不筛（默认）。
TRADING_SESSION_WINDOWS = {
    "am": (dtime(9, 30), dtime(11, 30)),
    "pm": (dtime(13, 0), dtime(15, 0)),
}

# 时段闸仅对日内周期有意义：日线及以上 bar 的 bar_time 按约定为 00:00，
# 落在 am/pm 窗口之外——若不加区分，am/pm 组合的日线回测会被整程跳过、
# 实盘 am 组合的 14:30 日线驱动也永远进不来（历史陷阱，见 session_allows_bar）。
_INTRADAY_PERIODS = {"1m", "5m", "15m", "30m", "1h", "60m"}


def session_allows(session: Optional[str], t: dtime) -> bool:
    """组合交易时段闸（时间维度）：session 非 am/pm（含 None/full/未知值）一律放行。

    回测传 bar_time.time()、实盘传墙钟 now_shanghai().time()，判定同口径。
    bar 维度请用 session_allows_bar（含日内周期判定）。
    """
    window = TRADING_SESSION_WINDOWS.get(session or "")
    if window is None:
        return True
    return window[0] <= t <= window[1]


def session_allows_bar(session: Optional[str], t: dtime, period: Optional[str]) -> bool:
    """组合交易时段闸（bar 维度）：时段约束仅对日内周期生效。

    日线及以上周期（1d/1w/1mon，bar_time 约定 00:00）不受 am/pm 窗口过滤——
    否则 am/pm 组合的日线回测会被整程跳过、实盘 am 组合的 14:30 日线驱动
    永远进不来。日内 bar（及 period 未知的 bar，保守视为日内）按窗口判定
    （回测传 bar_time、实盘传墙钟）。
    """
    if period is not None and period not in _INTRADAY_PERIODS:
        return True
    return session_allows(session, t)


# ---- 板块每手规则（实盘下单/审批整手口径；科创板 200 股起购）----
# 来源：project2 版本 _MARKET_RULES 表校准。转债（10 张）由 lot_size_for 单独处理。
_LOT_SIZE_RULES: dict = {
    ("688", ".SH"): 200,   # 科创板：200 股起购（超出部分可 1 股递增，整手口径取 200）
}


def lot_size_for_board(stock_code: str) -> int:
    """按板块返回每手股数：科创板 200，其余 100（转债口径另由 lot_size_for 处理）。"""
    code = (stock_code or "").upper().strip()
    for (prefix, suffix), lot in _LOT_SIZE_RULES.items():
        if code.startswith(prefix) and code.endswith(suffix):
            return lot
    return 100


#: 交易日序列缓存（2026-12-14 性能修复）：``trading_days_between`` 旧实现每次从
#: start 逐自然日走到 end，而回测的涨跌停档位解析按「每票 × 每个交易日」调用它
#: （start 取该票首根 bar）→ 10 年 × 数百只票 = 亿级 date 迭代，单次回测即可慢到
#: 数小时。改为「有序交易日数组 + bisect」，单次 O(log n)，口径逐字不变。
_DAY_GRID: dict = {"start": None, "end": None, "days": []}
_DAY_GRID_LOCK = threading.Lock()


def _trading_days_grid(start: date, end: date) -> list:
    """返回覆盖 ``[start, end]`` 的有序交易日列表（缺失区间自动向外扩建一次）。"""
    with _DAY_GRID_LOCK:
        days = _DAY_GRID["days"]
        if days and _DAY_GRID["start"] <= start and _DAY_GRID["end"] >= end:
            return days
        lo = start if _DAY_GRID["start"] is None else min(start, _DAY_GRID["start"])
        hi = end if _DAY_GRID["end"] is None else max(end, _DAY_GRID["end"])
        # 惰性导入：BUILTIN_CLOSURES 是纯数据表，不触发 live 模块的运行时依赖。
        from .live.calendar import BUILTIN_CLOSURES
        built = []
        day = lo
        while day <= hi:
            if day.weekday() < 5 and day not in BUILTIN_CLOSURES.get(day.year, frozenset()):
                built.append(day)
            day += timedelta(days=1)
        _DAY_GRID.update(start=lo, end=hi, days=built)
        return built


def reset_trading_day_cache() -> None:
    """清空交易日缓存（仅供测试在替换休市表后调用）。"""
    with _DAY_GRID_LOCK:
        _DAY_GRID.update(start=None, end=None, days=[])


def trading_days_between(start: Optional[date], end: Optional[date]) -> int:
    """交易日天数差（区间 ``(start, end]``），用内置休市表而非自然日。

    风控冷静期（``portfolio_strategies.risk_cooldown_days``）按交易日推进，
    跨周末/节假日必须正确：周末硬规则 + ``BUILTIN_CLOSURES``（上交所官方休市
    表，与 ``TradingCalendar`` 同一份数据；此处只复用数据表，不引入 live 运行时依赖）。
    表未收录的年份按「仅周末」计（与 TradingCalendar 的 fail-open 同口径）。

    ``start``/``end`` 任一缺失或 ``end <= start`` → 0（当日卖出当日 = 0 个已过
    交易日，冷静期 N=1 时正好拦当日、次日放行）。

    实现：交易日序列按需构建一次并缓存，之后每次查询两次 ``bisect``（O(log n)）。
    """
    if start is None or end is None or end <= start:
        return 0
    days = _trading_days_grid(start, end)
    return bisect_right(days, end) - bisect_right(days, start)

