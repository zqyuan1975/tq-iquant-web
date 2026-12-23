"""等权批次定量内核单测（eqw_v1）。

只测纯函数口径：N / target / 整手 / 费用感知 / 跳过原因 / 补放双门槛。
"""

from decimal import Decimal

from core.engine.equal_weight import (
    REASON_BELOW_LOT,
    REASON_BELOW_MIN,
    REASON_DUP_CODE,
    REASON_NO_CASH,
    compute_available,
    compute_equity_eff,
    over_cap_positions,
    plan_equal_weight_batch,
    plan_release_qty,
)


class _Order:
    def __init__(self, code, price, qty=100):
        self.stock_code = code
        self.price = Decimal(str(price))
        self.quantity = qty
        self.strategy_id = 1


def _lot(_code):
    return 100


def test_equity_eff_and_available():
    assert compute_equity_eff(1000, None) == Decimal("1000")
    assert compute_equity_eff(1000, 800) == Decimal("800")
    assert compute_equity_eff(1000, 0) == Decimal("1000")
    assert compute_available(
        1000, reserve_amount=50, committed=100, budget_used=200) == Decimal("650")
    assert compute_available(10, reserve_amount=50) == Decimal("0")


def test_target_is_avail_over_n_capped_by_single_position_cap():
    orders = [_Order("A", 10), _Order("B", 10)]
    plan = plan_equal_weight_batch(
        orders, equity_eff=Decimal("100000"), free_cash=Decimal("30000"),
        lot_of=_lot, cap_pct=Decimal("0.10"), min_amount=Decimal("2000"))
    # avail=30000, N=2 → 15000；单仓上限 10%×100000=10000 → target=10000
    assert plan.n == 2
    assert plan.target == Decimal("10000")
    assert [d.qty for d in plan.decisions] == [1000, 1000]
    assert all(d.accepted for d in plan.decisions)


def test_duplicate_code_counts_once_and_only_first_order_kept():
    orders = [_Order("A", 10), _Order("A", 10), _Order("B", 20)]
    plan = plan_equal_weight_batch(
        orders, equity_eff=Decimal("100000"), free_cash=Decimal("30000"),
        lot_of=_lot, cap_pct=Decimal("0.2"), min_amount=Decimal("2000"))
    assert plan.n == 2
    by_order = {id(d.order): d for d in plan.decisions}
    assert by_order[id(orders[0])].accepted
    assert by_order[id(orders[0])].qty == 1500
    assert by_order[id(orders[1])].reason == REASON_DUP_CODE
    assert by_order[id(orders[2])].accepted
    assert by_order[id(orders[2])].qty == 700


def test_below_lot_and_below_min_amount_are_skipped_with_reason():
    orders = [_Order("A", 100), _Order("B", 10)]
    plan = plan_equal_weight_batch(
        orders, equity_eff=Decimal("100000"), free_cash=Decimal("3000"),
        lot_of=_lot, cap_pct=Decimal("0.5"), min_amount=Decimal("2000"))
    # avail/N = 1500：A 一手 10000 元不足一手；B 一手 1000 元但 target<2000
    by_order = {id(d.order): d for d in plan.decisions}
    assert by_order[id(orders[0])].reason == REASON_BELOW_LOT
    assert by_order[id(orders[1])].reason == REASON_BELOW_MIN
    assert not plan.accepted


def test_no_cash_marks_every_candidate():
    orders = [_Order("A", 10)]
    plan = plan_equal_weight_batch(
        orders, equity_eff=Decimal("100000"), free_cash=Decimal("0"),
        lot_of=_lot, cap_pct=Decimal("0.1"), min_amount=Decimal("2000"))
    assert plan.decisions[0].reason == REASON_NO_CASH
    assert plan.target == Decimal("0")


def test_fee_aware_quantity_leaves_room_for_commission():
    orders = [_Order("A", 10)]
    # target=10005：1000 股=10000 + 最低佣金 5 = 10005 ≤ target；1000 股可买
    plan = plan_equal_weight_batch(
        orders, equity_eff=Decimal("100005"), free_cash=Decimal("10005"),
        lot_of=_lot, cap_pct=Decimal("1"), min_amount=Decimal("2000"),
        fee_of=lambda price, qty: Decimal("5"))
    assert plan.decisions[0].qty == 1000
    # target=10004 时 1000 股 + 5 元费用超 target → 退到 900 股
    plan2 = plan_equal_weight_batch(
        [_Order("A", 10)], equity_eff=Decimal("100004"),
        free_cash=Decimal("10004"), lot_of=_lot, cap_pct=Decimal("1"),
        min_amount=Decimal("2000"), fee_of=lambda price, qty: Decimal("5"))
    assert plan2.decisions[0].qty == 900


def test_release_requires_105_pct_full_and_80_pct_shrink():
    qty, mode = plan_release_qty(
        price=Decimal("10"), target=Decimal("10000"), avail=Decimal("10499"),
        lot=100, allow_shrink=False)
    assert (qty, mode) == (0, "wait")
    qty, mode = plan_release_qty(
        price=Decimal("10"), target=Decimal("10000"), avail=Decimal("10500"),
        lot=100, allow_shrink=False)
    assert (qty, mode) == (1000, "full")
    # 80% 门槛未达 → 等待
    qty, mode = plan_release_qty(
        price=Decimal("10"), target=Decimal("10000"), avail=Decimal("7999"),
        lot=100, allow_shrink=True)
    assert (qty, mode) == (0, "wait")
    qty, mode = plan_release_qty(
        price=Decimal("10"), target=Decimal("10000"), avail=Decimal("8000"),
        lot=100, allow_shrink=True)
    assert (qty, mode) == (800, "shrink")


def test_over_cap_positions_only_reports_existing_drift():
    class _Pos:
        def __init__(self, qty):
            self.quantity = qty

    hits = over_cap_positions(
        {"A": _Pos(2000), "B": _Pos(500)},
        price_of=lambda code: Decimal("10") if code == "A" else Decimal("10"),
        equity_eff=Decimal("100000"), cap_pct=Decimal("0.1"))
    # A: 2000×10=20000 > 10000；B: 5000 ≤ 10000
    assert [h[0] for h in hits] == ["A"]
    assert hits[0][2] == Decimal("0.2")
