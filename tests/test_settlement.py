"""Fee slabs, the fee cap, and the ledger."""

from __future__ import annotations

from decimal import Decimal

import pytest

from engine.models import PriorState, Settings
from engine.settlement import cap_fee, fee_rate_for, pyt_fee, settle


@pytest.fixture
def flat():
    return Settings()


@pytest.fixture
def banded():
    return Settings(fee_slab_mode="banded")


class TestSlabBoundaries:
    """The published table has a cliff at one lakh. These pin down which side
    of each boundary a value falls on."""

    @pytest.mark.parametrize("value, rate", [
        ("1", "5"),
        ("99999", "5"),
        ("100000", "5"),      # "up to Rs 1,00,000" is inclusive
        ("100001", "3"),
        ("199999", "3"),
        ("200000", "3"),      # "Rs 1,00,000 to Rs 2,00,000" is inclusive at the top
        ("200001", "1"),
        ("999999", "1"),
    ])
    def test_the_rate_at_and_either_side_of_each_boundary(self, value, rate):
        assert fee_rate_for(Decimal(value)) == Decimal(rate)

    @pytest.mark.parametrize("value, fee", [
        ("100000", "5000"),
        ("100001", "3000"),
        ("200000", "6000"),
        ("200001", "2000"),
    ])
    def test_the_fee_at_each_boundary(self, flat, value, fee):
        assert pyt_fee(Decimal(value), flat) == Decimal(fee)

    def test_one_more_rupee_of_cancelled_value_can_cut_the_fee_by_2000(self, flat):
        """The cliff is real and worth knowing about before a customer finds it."""
        at = pyt_fee(Decimal("100000"), flat)
        just_over = pyt_fee(Decimal("100001"), flat)
        assert at - just_over == Decimal("2000")

    def test_a_second_cliff_sits_at_two_lakh(self, flat):
        assert pyt_fee(Decimal("200000"), flat) - pyt_fee(Decimal("200001"), flat) == Decimal("4000")

    def test_zero_and_negative_values_attract_no_fee(self, flat):
        assert pyt_fee(Decimal("0"), flat) == Decimal("0")
        assert pyt_fee(Decimal("-100"), flat) == Decimal("0")


class TestBandedMode:
    """The alternative reading: each slab charged only on its own slice."""

    def test_below_the_first_boundary_both_modes_agree(self, flat, banded):
        for value in ("1000", "50000", "100000"):
            assert pyt_fee(Decimal(value), flat) == pyt_fee(Decimal(value), banded)

    def test_banded_removes_the_cliff(self, banded):
        at = pyt_fee(Decimal("100000"), banded)
        just_over = pyt_fee(Decimal("100001"), banded)
        assert just_over >= at
        assert just_over - at == Decimal("0")  # 3% of one rupee rounds to nothing

    def test_banded_charges_each_slice_at_its_own_rate(self, banded):
        # 5% of 1,00,000 + 3% of 1,00,000 + 1% of 50,000 = 5,000 + 3,000 + 500
        assert pyt_fee(Decimal("250000"), banded) == Decimal("8500")

    def test_flat_is_the_default_because_it_matches_the_hand_calculations(self, flat):
        assert flat.fee_slab_mode == "flat"
        assert pyt_fee(Decimal("90600"), flat) == Decimal("4530")


class TestFeeCap:
    def test_the_fee_is_untouched_when_there_is_room_for_it(self, flat):
        fee, capped = cap_fee(Decimal("4530"), Decimal("90600"), Decimal("65310"), flat)
        assert (fee, capped) == (Decimal("4530"), False)

    def test_the_fee_is_held_down_to_whatever_is_left(self, flat):
        fee, capped = cap_fee(Decimal("694"), Decimal("13870"), Decimal("13870"), flat)
        assert (fee, capped) == (Decimal("0"), True)

    def test_a_partial_cap_leaves_exactly_the_headroom(self, flat):
        fee, capped = cap_fee(Decimal("1000"), Decimal("10000"), Decimal("9600"), flat)
        assert (fee, capped) == (Decimal("400"), True)

    def test_charges_above_the_cancelled_value_give_zero_not_a_negative_fee(self, flat):
        fee, capped = cap_fee(Decimal("500"), Decimal("1000"), Decimal("1500"), flat)
        assert fee == Decimal("0") and capped is True

    def test_the_cap_can_be_switched_off(self):
        settings = Settings(cap_fee_at_refundable=False)
        fee, capped = cap_fee(Decimal("694"), Decimal("13870"), Decimal("13870"), settings)
        assert (fee, capped) == (Decimal("694"), False)


class TestLedger:
    """retained-first: the money pays for what the customer keeps, then
    supplier charges, then our fee."""

    def _settle(self, **kwargs):
        defaults = dict(
            amount_paid=Decimal("90600"),
            booking_total=Decimal("90600"),
            cancelled_value_all=Decimal("90600"),
            charges_all=Decimal("65310"),
            fee_this_request=Decimal("4530"),
            prior=PriorState.empty("B"),
        )
        return settle(**{**defaults, **kwargs})

    def test_a_full_cancellation_of_a_fully_paid_booking(self):
        cash, credit, workings = self._settle()
        assert workings["held"] == Decimal("90600")
        assert workings["retained"] == Decimal("0")
        assert cash.refund == Decimal("20760")
        assert credit.refund == Decimal("25290")

    def test_a_partial_cancellation_leaves_the_retained_value_alone(self):
        cash, _, workings = self._settle(
            amount_paid=Decimal("161580"),
            booking_total=Decimal("161580"),
            cancelled_value_all=Decimal("45820"),
            charges_all=Decimal("0"),
            fee_this_request=Decimal("2291"),
        )
        assert workings["retained"] == Decimal("115760")
        assert cash.refund == Decimal("43529")

    def test_a_part_paid_booking_produces_a_balance_due_not_a_refund(self):
        cash, credit, _ = self._settle(
            amount_paid=Decimal("104330"),
            booking_total=Decimal("347780"),
            cancelled_value_all=Decimal("347780"),
            charges_all=Decimal("225995"),
            fee_this_request=Decimal("3478"),
        )
        assert cash.refund == Decimal("0")
        assert cash.balance_due == Decimal("125143")
        assert credit.balance_due == Decimal("121665")

    def test_a_credit_note_is_always_at_least_as_good_as_cash(self):
        cash, credit, _ = self._settle()
        assert credit.refund >= cash.refund
        assert credit.refund - cash.refund == cash.pyt_fee

    def test_the_credit_note_carries_no_fee(self):
        _, credit, _ = self._settle()
        assert credit.pyt_fee == Decimal("0")

    def test_refund_and_balance_are_never_both_positive(self):
        for paid in ("0", "50000", "90600", "200000"):
            cash, credit, _ = self._settle(amount_paid=Decimal(paid))
            assert not (cash.refund > 0 and cash.balance_due > 0)
            assert not (credit.refund > 0 and credit.balance_due > 0)

    def test_an_earlier_refund_is_deducted_from_what_we_still_hold(self):
        """A second cancellation cannot pay out money the first already paid."""
        prior = PriorState(
            booking_id="B",
            cancelled_component_ids=frozenset({"C1"}),
            charges_levied=Decimal("1000"),
            fees_levied=Decimal("100"),
            refunds_issued=Decimal("5000"),
        )
        _, _, workings = self._settle(prior=prior)
        assert workings["held"] == Decimal("90600") - Decimal("5000")

    def test_earlier_charges_and_fees_are_carried_into_the_ledger(self):
        prior = PriorState(booking_id="B", charges_levied=Decimal("1000"), fees_levied=Decimal("100"))
        cash, _, workings = self._settle(
            charges_all=Decimal("65310") + Decimal("1100"),
            prior=prior,
        )
        assert workings["charges_all"] == Decimal("66410")
        assert cash.refund == Decimal("20760") - Decimal("1100")

    def test_the_ledger_identity_holds(self):
        """refund - balance_due == net, always."""
        for paid in ("0", "1000", "90600", "500000"):
            cash, credit, workings = self._settle(amount_paid=Decimal(paid))
            assert cash.refund - cash.balance_due == workings["net_cash"]
            assert credit.refund - credit.balance_due == workings["net_credit"]
