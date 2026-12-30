from decimal import Decimal

from core.engine.format import dec_str, fmt_money, fmt_price, fmt_qty, fmt_pct


def test_fmt_money_rounds_and_thousands():
    assert fmt_money(Decimal("1369882.7275000000")) == "1,369,882.73"
    assert fmt_money(-62322.46875) == "-62,322.47"
    assert fmt_money(0) == "0.00"


def test_fmt_price_three_decimals():
    assert fmt_price(Decimal("7.42")) == "7.420"
    assert fmt_price(6.589) == "6.589"


def test_fmt_qty_integer_thousands():
    assert fmt_qty(27100) == "27,100"
    assert fmt_qty(Decimal("76300.0")) == "76,300"


def test_fmt_pct_ratio_to_percent():
    assert fmt_pct(Decimal("0.062275")) == "6.23%"
    assert fmt_pct(0.05) == "5.00%"


def test_none_and_garbage_return_dash():
    assert fmt_money(None) == "—"
    assert fmt_price(None) == "—"
    assert fmt_qty(None) == "—"
    assert fmt_pct(None) == "—"
    assert fmt_money("not-a-number") == "—"


def test_dec_str_strips_decimal_operation_tail_zeros():
    # Decimal 乘除运算带 28 位精度尾零：API 展示字段必须输出干净定点串
    assert dec_str(Decimal("954742.5100000000000000000000")) == "954742.51"
    assert dec_str(Decimal("100000.0000")) == "100000"
    assert dec_str(Decimal("0.0000")) == "0"
    assert dec_str(Decimal("-0.001"), 2) == "0"
    assert dec_str(Decimal("1.005"), 2) == "1.01"
    assert dec_str(Decimal("-0.35957136"), 8) == "-0.35957136"
    assert dec_str(None) is None
    assert dec_str("not-a-number") is None
