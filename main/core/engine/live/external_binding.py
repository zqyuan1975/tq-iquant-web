"""外部信号显式绑定（XB 批次）——「来源=外部文件的公式 + 专用子策略」= 一条绑定。

设计（会话级切换，不新增账户抽象、不新增引擎）：

- 绑定四要素：公式名 / 来源=外部文件 / 方向 / 周期；
- 来源标记复用 ``formulas.engine`` 既有枚举值 ``external``（**不加列、不迁移**）：
  ``tq``=按名调通达信 / ``builtin``=内置解释器（仅回测）/ ``external``=外部文件
  驱动（回测不计算、不产生信号，实盘由预警文件注入）；
- 方向 v1 只允许买入语义（OPEN/ADD）：预警文件没有方向列，卖出一律走子策略
  既有风控（止损/止盈/移动止损/退出模式/最长持有交易日）；
- 周期取 ``strategies.period``（必填列）；「风控评估周期」是另一件事（会话级
  「错周期风控」+ 策略周期），页面上分开显示，避免混淆。

未配置任何绑定（会话内没有 engine=external 的公式）时，本模块所有判定返回空，
引擎/回测/接口行为与改动前逐字一致（默认关闭）。
"""
from typing import Iterable, List, Optional

from tq_iquant_shared.constants import SignalType

#: 公式来源=外部文件（formulas.engine 的新枚举值，不改表结构）
EXTERNAL_FORMULA_ENGINE = "external"
#: 绑定来源（接口/前端展示口径）
SOURCE_EXTERNAL_FILE = "external_file"
SOURCE_INTERNAL_FORMULA = "internal_formula"
#: v1 只有买入语义
DIRECTION_BUY = "buy"

BUY_SIGNAL_TYPES = frozenset({SignalType.OPEN, SignalType.ADD})
SELL_SIGNAL_TYPES = frozenset({SignalType.REDUCE, SignalType.CLOSE})

#: 1m 短线模板（页面上显式「套用模板」的默认值，不是隐式改写）：
#: 目标 6% / 止损 3% / 最长持有 1 个交易日（会话级 time_stop_bars，配合
#: exit_mode=signal 或 hybrid 生效）。
ONE_MINUTE_TEMPLATE = {
    "take_profit_ratio": 0.06,
    "stop_loss_ratio": 0.03,
    "time_stop_bars": 1,
}

#: 回测/详情里的标注文案（外部文件驱动的公式不参与回测）
BACKTEST_SKIP_NOTE = "该公式由外部文件驱动，未参与回测"
#: 会话标注文案（外部信号会话没有回测基准）
NO_BACKTEST_BASELINE_NOTE = "信号源=外部文件、无回测基准"


def is_external_formula(formula) -> bool:
    """公式是否标记为「来源=外部文件」（engine=external）。"""
    return getattr(formula, "engine", None) == EXTERNAL_FORMULA_ENGINE


def signal_source_of(formula) -> str:
    """公式来源口径（external_file / internal_formula）。"""
    return SOURCE_EXTERNAL_FILE if is_external_formula(formula) else (
        SOURCE_INTERNAL_FORMULA)


def binding_label(formula_name: str, direction: str, period: str) -> str:
    """绑定的人读标签：``短线突击[买/1m]``。"""
    dir_text = "买" if direction == DIRECTION_BUY else (direction or "—")
    return "%s[%s/%s]" % (formula_name or "—", dir_text, period or "—")


def bindings_text(bindings: Iterable[dict]) -> str:
    """可用绑定清单文案（逐行告警里给出可对照的完整清单）。"""
    labels = [
        binding_label(b.get("formula_name"), b.get("direction"),
                      b.get("period"))
        for b in bindings or []
    ]
    return "、".join(labels) if labels else "（本会话无外部文件绑定）"


def alias_hint(formula_name: str) -> str:
    """同一公式名挂在两个策略下时的别名提示。"""
    return ("请改用别名区分（如「%s@动量1号」），并让预警文件输出对应公式名"
            % (formula_name or "公式名"))


def external_formula_signal_error(signal_types: Iterable[str]) -> Optional[str]:
    """来源=外部文件的公式信号配置校验：只允许买入语义，且必须至少一条。

    返回错误消息或 None（通过）。默认关闭：非 external 公式不调用本函数。
    """
    types = [str(t) for t in (signal_types or [])]
    if not types:
        return ("来源=外部文件的公式必须至少配置一条买入信号"
                "（OPEN/ADD），否则外部信号无法产生委托")
    bad = sorted({t for t in types if t in ("REDUCE", "CLOSE")})
    if bad:
        return (
            "来源=外部文件的公式只支持买入语义（OPEN/ADD），收到卖出语义 %s。"
            "预警文件没有方向列，卖出一律走子策略既有风控"
            "（止损/止盈/移动止损/退出模式/最长持有）"
            % "/".join(bad))
    return None


def binding_summary(
    strategy_id: int,
    strategy_name: str,
    portfolio_id: Optional[int],
    formula_name: str,
    period: str,
    *,
    stop_loss_ratio=None,
    take_profit_ratio=None,
    trailing_stop_ratio=None,
) -> dict:
    """一条绑定的接口摘要（只读展示：来源/方向/周期/策略级风控参数）。"""
    return {
        "strategy_id": strategy_id,
        "strategy_name": strategy_name,
        "portfolio_id": portfolio_id,
        "formula_name": formula_name,
        "source": SOURCE_EXTERNAL_FILE,
        "direction": DIRECTION_BUY,
        "period": period,
        "label": binding_label(formula_name, DIRECTION_BUY, period),
        "risk": {
            "stop_loss_ratio": (
                float(stop_loss_ratio) if stop_loss_ratio is not None else None),
            "take_profit_ratio": (
                float(take_profit_ratio)
                if take_profit_ratio is not None else None),
            "trailing_stop_ratio": (
                float(trailing_stop_ratio)
                if trailing_stop_ratio is not None else None),
        },
    }


def binding_keys(bindings: List[dict]) -> List[str]:
    """绑定唯一性键 ``(公式名, 方向, 周期)`` 的字符串形式（报告用）。"""
    return [
        "%s|%s|%s" % (b.get("formula_name") or "", b.get("direction") or "",
                      b.get("period") or "")
        for b in bindings or []
    ]
