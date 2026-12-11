"""Money handling: Decimal only, and rounding at the defined points."""

from __future__ import annotations

from decimal import Decimal

import pytest

from engine.models import ComponentQuote, PolicyWindow, Settings
from engine.money import (
    dec,
    fmt_amount,
    fmt_inr,
    percent_of,
    require,
    to_rupees,
    total,
    total_known,
)


class TestHalfEvenRounding:
    """Half-even is not a style choice; the worked examples pin it down."""

    def test_example_5_fee_of_1992_point_5_rounds_down_to_even(self):
        # 5% of 39,850 = 1,992.50 and the support team recorded 1,992
        assert to_rupees(percent_of(Decimal("5"), Decimal("39850"))) == Decimal("1992")

    def test_example_4_fee_of_693_point_5_rounds_up_to_even(self):
        # 5% of 13,870 = 693.50 and the support team recorded 694
        assert to_rupees(percent_of(Decimal("5"), Decimal("13870"))) == Decimal("694")

    def test_no_single_mode_other_than_half_even_explains_both(self):
        half_up = (Decimal("1993"), Decimal("694"))
        half_down = (Decimal("1992"), Decimal("693"))
        observed = (
            to_rupees(percent_of(Decimal("5"), Decimal("39850"))),
            to_rupees(percent_of(Decimal("5"), Decimal("13870"))),
        )
        assert observed == (Decimal("1992"), Decimal("694"))
        assert observed != half_up and observed != half_down

    @pytest.mark.parametrize(
        "value, expected",
        [
            ("0.5", "0"), ("1.5", "2"), ("2.5", "2"), ("3.5", "4"),
            ("-0.5", "0"), ("-1.5", "-2"), ("-2.5", "-2"),
            ("0.4999", "0"), ("0.5001", "1"),
        ],
    )
    def test_ties_go_to_the_even_neighbour(self, value, expected):
        assert to_rupees(Decimal(value)) == Decimal(expected)


class TestNoFloats:
    def test_dec_refuses_a_float(self):
        with pytest.raises(TypeError):
            dec(0.1)

    def test_models_refuse_a_float_for_money(self):
        with pytest.raises(Exception):
            PolicyWindow(
                basis="HOURS", max_before="24", charge_type="PERCENT",
                value=50.0, source_clause="x",
            )

    def test_decimal_from_string_is_exact(self):
        assert dec("0.1") + dec("0.2") == dec("0.3")

    def test_blank_becomes_none_not_zero(self):
        assert dec("") is None
        assert dec(None) is None
        assert dec("0") == Decimal("0")

    def test_require_rejects_blank(self):
        with pytest.raises(ValueError):
            require("", "sell_price")

    def test_commas_are_tolerated_in_source_strings(self):
        assert dec("1,05,150") == Decimal("105150")


class TestUnknownIsNotZero:
    def test_total_collapses_to_none_if_any_part_is_unknown(self):
        assert total([Decimal("10"), Decimal("5")]) == Decimal("15")
        assert total([Decimal("10"), None]) is None

    def test_total_known_keeps_the_parts_we_do_know(self):
        assert total_known([Decimal("10"), None, Decimal("5")]) == Decimal("15")

    def test_an_empty_set_of_charges_is_zero_not_unknown(self):
        assert total([]) == Decimal("0")


class TestFormatting:
    @pytest.mark.parametrize(
        "amount, expected",
        [
            ("0", "Rs 0"),
            ("694", "Rs 694"),
            ("20760", "Rs 20,760"),
            ("105150", "Rs 1,05,150"),
            ("1031210", "Rs 10,31,210"),
            ("-694", "-Rs 694"),
        ],
    )
    def test_rupees_use_indian_digit_grouping(self, amount, expected):
        assert fmt_inr(Decimal(amount)) == expected

    def test_unknown_rupees_say_so(self):
        assert fmt_inr(None) == "not determined"

    def test_supplier_amounts_keep_their_currency(self):
        assert fmt_amount(Decimal("1500"), "THB") == "THB 1,500"
        assert fmt_amount(Decimal("2.6187"), "THB") == "THB 2.6187"
        assert fmt_amount(Decimal("150"), "USD") == "USD 150"
        assert fmt_amount(Decimal("3500"), "INR") == "Rs 3,500"
