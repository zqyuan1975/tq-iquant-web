"""「不设持仓上限 + 动态等权」批次定量内核（2026-12-23）。

**只提供纯函数**：回测单组合成交步与实盘 ``_allocate_batch_buys`` 共用同一套
口径，避免两端各写一份「N / target / 整手 / 费用复核」而慢慢漂移。
开关关闭时调用方**不进入本模块**，历史行为逐位不变。

口径（``equal_weight_batch_version = eqw_v1``）：

    E_eff  = min(total_value, equity_cap) if equity_cap else total_value
    avail  = max(0, free_cash − reserve − committed − budget_used)
    N      = 本批唯一代码的可执行 OPEN 信号数
    target = min(avail / N, single_position_cap_pct × E_eff)
    qty    = 整手向下，费用感知复核（价×量 + 佣金 + 过户费 ≤ target）

N=0 或 avail=0 → 全部记 ``equal_weight_no_cash``；target 低于一手或低于
``equal_weight_min_position_amount`` → 跳过并留痕，**不跨股票合并、不做批内
再分配**，余数留现金。同码多信号只按代码计一次 N（保留首单）。
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable, Dict, List, Optional

EQW_BATCH_VERSION = "eqw_v1"

REASON_ALLOCATED = "equal_weight_allocated"
REASON_NO_CASH = "equal_weight_no_cash"
REASON_BELOW_LOT = "equal_weight_below_lot"
REASON_BELOW_MIN = "equal_weight_below_min_amount"
REASON_DUP_CODE = "equal_weight_duplicate_code"
REASON_INVALID = "equal_weight_invalid_order"
REASON_OVER_CAP = "single_position_over_cap"

# 资金释放补放门槛（与实盘 09:30–09:40 同一口径）
RELEASE_FULL_BUFFER = Decimal("1.05")
RELEASE_MIN_FILL_RATIO = Decimal("0.8")


def _dec(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value or 0))
    except Exception:  # noqa: BLE001 — 非法值按 0 处理（保守）
        return Decimal("0")


def zero_fee(price: Decimal, qty: int) -> Decimal:  # noqa: ARG001
    """默认费用模型：0（调用方未提供费率时不做费用复核）。"""
    return Decimal("0")


@dataclass
class EqwDecision:
    """单笔等权审批结果（``order.quantity`` 已就地写入最终数量）。"""

    order: object
    code: str
    qty: int
    accepted: bool
    reason: str
    target: Decimal = Decimal("0")
    price: Decimal = Decimal("0")
    equity_eff: Decimal = Decimal("0")
    avail: Decimal = Decimal("0")
    n: int = 0
    target_amount: Decimal = Decimal("0")   # 本单等权目标金额（= target）
    extra: dict = field(default_factory=dict)


@dataclass
class BatchPlan:
    equity_eff: Decimal = Decimal("0")
    avail: Decimal = Decimal("0")
    n: int = 0
    target: Decimal = Decimal("0")
    decisions: List[EqwDecision] = field(default_factory=list)

    @property
    def accepted(self) -> List[EqwDecision]:
        return [d for d in self.decisions if d.accepted]

    @property
    def skipped_reasons(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for d in self.decisions:
            if d.accepted:
                continue
            counts[d.reason] = counts.get(d.reason, 0) + 1
        return counts


def compute_equity_eff(total_value, equity_cap=None) -> Decimal:
    """E_eff = min(total_value, equity_cap)（equity_cap 为空/非正 → total_value）。"""
    equity = _dec(total_value)
    if equity_cap is not None:
        cap = _dec(equity_cap)
        if cap > 0:
            return min(equity, cap)
    return equity


def compute_available(
    free_cash, *, reserve_amount=0, committed=0, budget_used=0,
) -> Decimal:
    """avail = max(0, 自由现金 − 现金留存 − 已提交未成交预留 − 额度已用)。"""
    avail = (_dec(free_cash) - _dec(reserve_amount)
             - _dec(committed) - _dec(budget_used))
    return avail if avail > 0 else Decimal("0")


def plan_equal_weight_batch(
    orders: List[object],
    *,
    equity_eff,
    free_cash,
    reserve_amount=0,
    committed=0,
    budget_used=0,
    lot_of: Callable[[str], int],
    price_of: Optional[Callable[[object], Optional[Decimal]]] = None,
    fee_of: Optional[Callable[[Decimal, int], Decimal]] = None,
    cap_pct=Decimal("0.10"),
    min_amount=Decimal("2000"),
    executable: Optional[Callable[[object], bool]] = None,
) -> BatchPlan:
    """对一个执行批次的 OPEN 候选做等权定量（就地写 ``order.quantity``）。

    orders        已按信号优先级排序的 BUY OPEN 候选（同码重复只保留首单）。
    executable    可选可执行性回调（涨跌停/停牌不可执行 → 不计入 N、跳过）。
    """
    price_of = price_of or (lambda o: getattr(o, "price", None))
    fee_of = fee_of or zero_fee
    cap = _dec(cap_pct)
    min_amt = _dec(min_amount)
    plan = BatchPlan(
        equity_eff=_dec(equity_eff),
        avail=compute_available(
            free_cash, reserve_amount=reserve_amount,
            committed=committed, budget_used=budget_used),
    )
    seen: set = set()
    candidates: List[tuple] = []
    for order in orders or []:
        code = getattr(order, "stock_code", "") or ""
        price = price_of(order)
        if not code or price is None or _dec(price) <= 0:
            plan.decisions.append(EqwDecision(
                order=order, code=code, qty=0, accepted=False,
                reason=REASON_INVALID, equity_eff=plan.equity_eff,
                avail=plan.avail))
            continue
        if code in seen:
            plan.decisions.append(EqwDecision(
                order=order, code=code, qty=0, accepted=False,
                reason=REASON_DUP_CODE, price=_dec(price),
                equity_eff=plan.equity_eff, avail=plan.avail))
            continue
        seen.add(code)
        if executable is not None and not executable(order):
            plan.decisions.append(EqwDecision(
                order=order, code=code, qty=0, accepted=False,
                reason=REASON_INVALID, price=_dec(price),
                equity_eff=plan.equity_eff, avail=plan.avail))
            continue
        candidates.append((order, code, _dec(price)))
    plan.n = len(candidates)

    if plan.n == 0 or plan.avail <= 0:
        for order, code, price in candidates:
            plan.decisions.append(EqwDecision(
                order=order, code=code, qty=0, accepted=False,
                reason=REASON_NO_CASH, price=price,
                equity_eff=plan.equity_eff, avail=plan.avail, n=plan.n))
        return plan

    target = plan.avail / Decimal(plan.n)
    cap_amount = cap * plan.equity_eff if cap > 0 else None
    if cap_amount is not None and cap_amount > 0:
        target = min(target, cap_amount)
    plan.target = target

    for order, code, price in candidates:
        lot = int(lot_of(code) or 1)
        qty = _fee_aware_qty(price, target, lot, fee_of)
        if qty < lot:
            plan.decisions.append(EqwDecision(
                order=order, code=code, qty=0, accepted=False,
                reason=REASON_BELOW_LOT, price=price, target=target,
                equity_eff=plan.equity_eff, avail=plan.avail, n=plan.n))
            continue
        if min_amt > 0 and target < min_amt:
            plan.decisions.append(EqwDecision(
                order=order, code=code, qty=0, accepted=False,
                reason=REASON_BELOW_MIN, price=price, target=target,
                equity_eff=plan.equity_eff, avail=plan.avail, n=plan.n))
            continue
        order.quantity = qty
        plan.decisions.append(EqwDecision(
            order=order, code=code, qty=qty, accepted=True,
            reason=REASON_ALLOCATED, price=price, target=target,
            equity_eff=plan.equity_eff, avail=plan.avail, n=plan.n,
            target_amount=target))
    return plan


def _fee_aware_qty(price: Decimal, target: Decimal, lot: int,
                   fee_of: Callable[[Decimal, int], Decimal]) -> int:
    """整手向下取整 + 费用感知复核：价×量 + 费用 ≤ target。"""
    if price <= 0 or target <= 0 or lot <= 0:
        return 0
    qty = int(target / price / lot) * lot
    while qty >= lot:
        if price * qty + fee_of(price, qty) <= target:
            return qty
        qty -= lot
    return 0


def plan_release_qty(
    *, price, target, avail, lot, fee_of=None,
    full_buffer=RELEASE_FULL_BUFFER,
    min_fill_ratio=RELEASE_MIN_FILL_RATIO,
    allow_shrink=False,
) -> tuple:
    """资金释放补放的单笔决策（对齐实盘 09:30–09:40 口径）。

    返回 ``(qty, mode)``，mode ∈ ``full`` / ``shrink`` / ``wait``：
      - 可用 ≥ 目标 × 1.05 → 全尺寸（qty = 整手目标量）；
      - 否则仅当 allow_shrink 且可用 ≥ 目标 × 80% → 按可用额整手缩量；
      - 其余 → 等待下一轮（09:40 后由调用方交回 deferred，绝不补报）。
    """
    fee_of = fee_of or zero_fee
    price = _dec(price)
    target = _dec(target)
    avail = _dec(avail)
    lot = int(lot or 1)
    if price <= 0 or target <= 0 or lot <= 0:
        return 0, "wait"
    if avail >= target * _dec(full_buffer):
        qty = _fee_aware_qty(price, target, lot, fee_of)
        return (qty, "full") if qty >= lot else (0, "wait")
    if allow_shrink and avail >= target * _dec(min_fill_ratio):
        qty = _fee_aware_qty(price, avail, lot, fee_of)
        return (qty, "shrink") if qty >= lot else (0, "wait")
    return 0, "wait"


def resolve_order_amount_cap(ctx, strategy_fund) -> Optional[Decimal]:
    """单笔金额硬上限 = min(max_order_amount, max_order_pct_equity × 策略资金)。

    None/0 = 不限；等权模式恢复该闸后与普通审批段同式（语义：金额上限随
    净值等比伸缩），用于等权定量后的整手削量。
    """
    cap = getattr(ctx, "max_order_amount", None)
    cap = _dec(cap) if cap is not None else None
    pct = getattr(ctx, "max_order_pct_equity", None)
    pct = _dec(pct) if pct is not None else None
    if pct is not None and pct > 0:
        eq_cap = pct * _dec(strategy_fund)
        cap = eq_cap if cap is None else min(cap, eq_cap)
    if cap is not None and cap <= 0:
        return None
    return cap


def cap_qty_by_amount(qty, price, cap, lot) -> int:
    """按单笔金额上限整手向下削量；0 = 不足一手。"""
    price = _dec(price)
    cap = _dec(cap)
    lot = int(lot or 1)
    if cap is None or cap <= 0 or price is None or price <= 0 or qty <= 0:
        return int(qty or 0)
    return int(cap / price / lot) * lot


def over_cap_positions(positions: Dict[str, object],
    *,
    price_of: Callable[[str], Optional[Decimal]],
    equity_eff,
    cap_pct=Decimal("0.10"),
) -> List[tuple]:
    """单仓上限漂移检测：返回 [(code, market_value, ratio)]。

    只对新买入做硬约束；旧仓漂移仅告警（``single_position_over_cap``）。
    """
    cap = _dec(cap_pct)
    equity = _dec(equity_eff)
    if cap <= 0 or equity <= 0:
        return []
    hits: List[tuple] = []
    limit = cap * equity
    for code, pos in (positions or {}).items():
        qty = int(getattr(pos, "quantity", 0) or 0)
        if qty <= 0:
            continue
        price = price_of(code)
        if price is None or _dec(price) <= 0:
            continue
        value = _dec(price) * qty
        if value > limit:
            hits.append((code, value, value / equity))
    return hits
