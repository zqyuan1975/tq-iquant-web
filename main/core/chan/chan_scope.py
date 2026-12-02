"""缠论链路的**口径声明**与**数据下限**（显式规则，接口/页面/护栏测试共用）。

两条硬约束，写在这里而不是散落在文档里：

1. **数据下限**（显式，不许靠"数据不够自然判不出"的隐式行为）
   - ``DAILY_MIN_BARS = 60``：日线不足 60 根的票**不判买点**（上市/缓存不足
     60 个交易日），且必须在结果里逐票列出「被排除」：代码 + 实际根数 + 需要根数。
   - ``MIN30_MIN_BARS = 30``：30 分钟不足 30 根时入场确认直接记 ``insufficient``。

2. **口径自述**（缠论只讲自己的筛选口径，不做跨模块对照）
   缠论链路（票池/三步选股/30 分钟判定/纪律）有一套自有的筛选口径：总市值分档、
   换手率区间、近 20 日真实日均成交额 × 大盘量能系数、妖股/暴雷判据，**不设次新
   剔除**。接口与页面只披露这套口径本身。

   口径独立由代码级护栏保证：``tests/unit/test_chan_scope_guard.py`` 做 AST 扫描，
   禁止缠论链路 import 平台其他选股模块。护栏约束的是代码引用，不是页面文案。

   注意区分：vendored ``strategy/screening.py`` 是**缠论自己的策略模块**（三步法
   买点/威科夫），与平台其他选股的 ``core/selection`` 是两套东西，不是混用。
"""
from __future__ import annotations

from typing import Any, Dict

#: 日线最少根数：不足即不判买点（与 vendored ``strategy/screening.py`` 的 60 对齐）
DAILY_MIN_BARS: int = 60

#: 30 分钟最少根数：不足即 ``insufficient``（与 chan_engine_runner 的 30 对齐）
MIN30_MIN_BARS: int = 30

#: 口径声明（接口/页面原样展示；测试断言 independent_of_selection 必须为 True）
#: 只描述缠论自己的筛选口径，不列其他选股模块的闸门做对照。
SCOPE: Dict[str, Any] = {
    "chain": "缠论三步曲",
    "independent_of_selection": True,
    "pool_rule": "缠论自有（原包口径：总市值分档/换手率/近20日均额×量能系数/妖股暴雷判据，不设次新剔除）",
    "data_limits": {
        "daily_min_bars": DAILY_MIN_BARS,
        "min30_min_bars": MIN30_MIN_BARS,
        "daily_insufficient_action": "不判买点，且在结果中逐票列出（代码/实际根数/需要根数）",
        "min30_insufficient_action": "入场确认记 insufficient，不出结论",
    },
}


def data_limits() -> Dict[str, Any]:
    """接口用：数据下限与口径声明（与 SCOPE["data_limits"] 同源）。"""
    return {"daily_min_bars": DAILY_MIN_BARS,
            "min30_min_bars": MIN30_MIN_BARS,
            "scope": dict(SCOPE)}
