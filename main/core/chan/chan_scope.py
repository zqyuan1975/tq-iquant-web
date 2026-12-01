"""缠论链路的**口径声明**与**数据下限**（显式规则，接口/页面/护栏测试共用）。

两条硬约束，写在这里而不是散落在文档里：

1. **数据下限**（显式，不许靠"数据不够自然判不出"的隐式行为）
   - ``DAILY_MIN_BARS = 60``：日线不足 60 根的票**不判买点**（上市/缓存不足
     60 个交易日），且必须在结果里逐票列出「被排除」：代码 + 实际根数 + 需要根数。
   - ``MIN30_MIN_BARS = 30``：30 分钟不足 30 根时入场确认直接记 ``insufficient``。

2. **口径独立**（缠论 ≠ 条件选股，两套闸门不得互串）
   缠论链路（票池/三步选股/30 分钟判定/纪律）**不得引用**平台条件选股的闸门：
   流通市值 20 亿、次新 365 天、条件选股口径的 ST/退市。护栏是代码级测试
   （``tests/unit/test_chan_scope_guard.py`` 做 AST 扫描），不是文档约定。

   注意区分：vendored ``strategy/screening.py`` 是**缠论自己的策略模块**（三步法
   买点/威科夫），与平台条件选股的 ``core/selection`` 是两套东西，不是混用。
"""
from __future__ import annotations

from typing import Any, Dict, Tuple

#: 日线最少根数：不足即不判买点（与 vendored ``strategy/screening.py`` 的 60 对齐）
DAILY_MIN_BARS: int = 60

#: 30 分钟最少根数：不足即 ``insufficient``（与 chan_engine_runner 的 30 对齐）
MIN30_MIN_BARS: int = 30

#: 明确禁止进入缠论链路的条件选股闸门（护栏测试按这些口径断言）
FORBIDDEN_SELECTION_GATES: Tuple[str, ...] = (
    "流通市值20亿",
    "次新365天",
    "ST/退市（条件选股口径）",
)

#: 口径声明（接口/页面原样展示；测试断言 independent_of_selection 必须为 True）
SCOPE: Dict[str, Any] = {
    "chain": "缠论三步曲",
    "independent_of_selection": True,
    "pool_rule": "缠论自有（原包口径：总市值分档/换手率/近20日均额/妖股暴雷，不设次新闸）",
    "forbidden_selection_gates": list(FORBIDDEN_SELECTION_GATES),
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


#: _v1.2 原始定义的出处与原文摘录（页面原样展示，便于直接对回原包）。
#: SHA256 与字节数在 tests/unit/test_chan_scope_guard.py 里按 vendor 实际文件校验，
#: 一旦 vendor 该文件被改动，展示的哈希就会失真，测试立刻红。
V12_SOURCE: Dict[str, Any] = {
    "file": "strategy/three_step.py",
    "function": "run_three_step",
    "lines": "L179-233",
    "bytes": 14398,
    "sha256_prefix": "8f6dec37d263c766",
    "external_path": r"D:\project\chan-woolfolk-quant_v1.2\scripts\strategy\three_step.py",
    "byte_identical": True,
    "quotes": [
        'L185  if wy.get("passed") and ma.get("operable"):',
        'L196  "total_score": wy.get("score", 0) * 2 + ma.get("score", 0)',
        'L204  passed.sort(key=lambda x: (x["total_score"], x["wyckoff_score"]), reverse=True)',
        "L205  core_pool = passed[:top_n]",
        "L206  backup_pool = passed[top_n:] if len(passed) > top_n else []",
        "L211  if len(core_pool) < top_n:",
        'L218      if wy.get("passed") or ma.get("operable"):',
        "L233      backup_pool = half_passed  # 半达标者全部进补充池",
    ],
    "notes": [
        "top_n 默认 3（run_three_step(top_n=3)），核心池容量=3",
        "补充池两个来源互斥：达标溢出（len(passed)>3）时取 passed[3:]；"
        "否则仅当核心池<3 时取「威科夫≥2 或 均线≥5」的半达标者，均不限量",
    ],
}
