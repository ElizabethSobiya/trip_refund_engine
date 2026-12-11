"""The five hand-calculated examples.

These are the closest thing to a specification the data pack has: five cases a
human worked out on paper. If the engine disagrees with any of them, the engine
is wrong until proven otherwise - so each one is asserted to the rupee, and the
component-level charges are asserted too, because matching a total by accident
is easy and matching every line is not.

None of the five appear in cancellation_requests.csv; they are historical, so
the requests are reconstructed from the headers in worked_examples.md.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from engine.models import CancellationRequest, Flag, Status
from engine.quote import quote

from tests.conftest import ist


def _request(request_id, booking_id, when, cancel, reason):
    return CancellationRequest(
        request_id=request_id,
        booking_id=booking_id,
        requested_at_ist=ist(when),
        cancel=cancel,
        reason=reason,
    )


def _run(snapshot, settings, request):
    return quote(request, snapshot, settings, processed_at=request.requested_at_ist)


def _charges(result):
    return {c.component_id: c.customer_charge_inr for c in result.cancelled_components}


# --------------------------------------------------------------------------- #

class TestExample1:
    """PYT-26102, whole trip, 3 Dec. Refund Rs 20,760."""

    @pytest.fixture
    def result(self, snapshot, settings):
        return _run(
            snapshot, settings,
            _request("WE-1", "PYT-26102", "2026-12-03 11:00", "ALL", "Change of plans."),
        )

    def test_the_refund_is_20760(self, result):
        assert result.cash.refund == Decimal("20760")

    def test_every_component_charge_matches_the_hand_calculation(self, result):
        assert _charges(result) == {
            "PYT-26102-C01": Decimal("15660"),   # Air India Express, non-refundable
            "PYT-26102-C02": Decimal("0"),       # Bali Drivers, 9 days out
            "PYT-26102-C03": Decimal("29920"),   # Ubud Jungle, non-refundable rate
            "PYT-26102-C04": Decimal("0"),       # Mount Batur, 10 days out
            "PYT-26102-C05": Decimal("0"),
            "PYT-26102-C06": Decimal("0"),       # Seminyak, 11 days out
            "PYT-26102-C07": Decimal("15660"),
            "PYT-26102-C08": Decimal("4070"),    # visa, assumed submitted
        }

    def test_the_totals_match(self, result):
        assert result.cancelled_value == Decimal("90600")
        assert result.supplier_charges == Decimal("65310")
        assert result.cash.pyt_fee == Decimal("4530")
        assert result.amount_paid == Decimal("90600")

    def test_the_fee_is_charged_on_the_non_refundable_parts_too(self, result):
        """4,530 is 5% of the whole 90,600, not 5% of the refundable 25,290."""
        refundable = result.cancelled_value - result.supplier_charges
        assert refundable == Decimal("25290")
        assert result.cash.pyt_fee == Decimal("4530")
        assert result.cash.pyt_fee != Decimal("1265")  # 5% of the refundable part

    def test_the_credit_note_is_the_fee_larger(self, result):
        assert result.credit.refund == Decimal("25290")
        assert result.difference_cash_vs_credit == Decimal("4530")


class TestExample2:
    """PYT-26108, one Phuket hotel, 20 days out. Refund Rs 43,529."""

    @pytest.fixture
    def result(self, snapshot, settings):
        return _run(
            snapshot, settings,
            _request(
                "WE-2", "PYT-26108", "2026-12-02 15:30", "PYT-26108-C06",
                "Dropping Phuket, extending Bangkok separately.",
            ),
        )

    def test_the_refund_is_43529(self, result):
        assert result.cash.refund == Decimal("43529")

    def test_the_hotel_is_free_to_cancel_20_days_out(self, result):
        component = result.cancelled_components[0]
        assert component.days_before == 20
        assert component.customer_charge_inr == Decimal("0")
        assert "more than 7 days" in component.window_description

    def test_the_fee_is_charged_even_though_nothing_was_charged_by_the_supplier(
        self, result
    ):
        assert result.supplier_charges == Decimal("0")
        assert result.cash.pyt_fee == Decimal("2291")

    def test_only_the_cancelled_component_counts_not_the_whole_booking(self, result):
        assert result.cancelled_value == Decimal("45820")
        assert result.retained_value == Decimal("115760")
        assert result.amount_paid == Decimal("161580")


class TestExample3:
    """PYT-26114, whole trip, 4 days out, credit note. Rs 39,395."""

    @pytest.fixture
    def result(self, snapshot, settings):
        return _run(
            snapshot, settings,
            _request("WE-3", "PYT-26114", "2026-12-05 10:10", "ALL", "Medical reasons."),
        )

    def test_the_credit_note_is_39395(self, result):
        assert result.credit.refund == Decimal("39395")

    def test_the_credit_note_waives_the_fee_entirely(self, result):
        assert result.credit.pyt_fee == Decimal("0")
        assert result.cash.pyt_fee == Decimal("4740")
        assert result.credit.refund - result.cash.refund == Decimal("4740")

    def test_the_two_partial_charges_are_both_50_percent_of_the_sell_price(self, result):
        charges = _charges(result)
        # Patong: 3-7 days band, 50% of 30,370
        assert charges["PYT-26114-C03"] == Decimal("15185")
        # Ao Nang: 5-9 days band, 50% of 17,820
        assert charges["PYT-26114-C06"] == Decimal("8910")

    def test_the_percentage_is_taken_on_the_sell_price_not_the_supplier_cost(
        self, result, snapshot
    ):
        """15,185 is half of 30,370. Half of the 10,400 THB cost would be nothing like it."""
        component = snapshot.components["PYT-26114-C03"]
        assert component.sell_price_inr == Decimal("30370")
        assert component.supplier_cost == Decimal("10400")
        assert _charges(result)["PYT-26114-C03"] == component.sell_price_inr / 2

    def test_the_phi_phi_tour_is_free_at_117_hours_out(self, result):
        component = next(
            c for c in result.cancelled_components if c.component_id == "PYT-26114-C04"
        )
        assert component.hours_before > Decimal("24")
        assert component.customer_charge_inr == Decimal("0")

    def test_the_totals_match(self, result):
        assert result.cancelled_value == Decimal("94810")
        assert result.supplier_charges == Decimal("55415")


class TestExample4:
    """PYT-26115, one theme park ticket. The negative refund case.

    The hand calculation lands on -694: Universal Studios keep the whole ticket
    price, and our 5% fee on top leaves the customer owing us 694 rupees for
    the privilege of having been charged in full. We treat that as a bug in the
    rule rather than a number to reproduce, and cap the fee - but both
    behaviours are asserted, because the deviation has to be deliberate and
    switchable rather than quietly baked in.
    """

    REQUEST = ("WE-4", "PYT-26115", "2026-12-01 09:45", "PYT-26115-C04",
               "Kids not keen on the theme park.")

    def test_the_supplier_keeps_the_whole_ticket_price(self, snapshot, settings):
        result = _run(snapshot, settings, _request(*self.REQUEST))
        assert result.cancelled_value == Decimal("13870")
        assert result.supplier_charges == Decimal("13870")

    def test_with_the_cap_on_the_refund_is_zero_and_the_fee_is_flagged(
        self, snapshot, settings
    ):
        assert settings.cap_fee_at_refundable is True
        result = _run(snapshot, settings, _request(*self.REQUEST))
        assert result.cash.refund == Decimal("0")
        assert result.cash.balance_due == Decimal("0")
        assert result.cash.pyt_fee == Decimal("0")
        assert result.has_flag(Flag.FEE_CAPPED)

    def test_with_the_cap_off_the_hand_calculation_is_reproduced_exactly(
        self, snapshot, settings
    ):
        uncapped = settings.model_copy(update={"cap_fee_at_refundable": False})
        result = _run(snapshot, uncapped, _request(*self.REQUEST))
        assert result.cash.pyt_fee == Decimal("694")
        assert result.cash.balance_due == Decimal("694")
        assert result.cash.refund == Decimal("0")
        # -694 in the worked example == a balance due of 694 here
        assert result.cash.refund - result.cash.balance_due == Decimal("-694")
        assert result.has_flag(Flag.BALANCE_DUE)
        assert not result.has_flag(Flag.FEE_CAPPED)

    def test_the_fee_of_694_is_half_even_rounding_of_693_point_5(self, snapshot, settings):
        uncapped = settings.model_copy(update={"cap_fee_at_refundable": False})
        result = _run(snapshot, uncapped, _request(*self.REQUEST))
        exact = Decimal("13870") * Decimal("5") / Decimal("100")
        assert exact == Decimal("693.5")
        assert result.cash.pyt_fee == Decimal("694")

    def test_a_credit_note_still_leaves_the_customer_whole(self, snapshot, settings):
        """With no fee at all, the customer is only out the supplier's charge."""
        result = _run(snapshot, settings, _request(*self.REQUEST))
        assert result.credit.refund == Decimal("0")
        assert result.credit.balance_due == Decimal("0")


class TestExample5:
    """PYT-26121, Krabi hotel plus transfer. Refund Rs 37,858."""

    @pytest.fixture
    def result(self, snapshot, settings):
        return _run(
            snapshot, settings,
            _request(
                "WE-5", "PYT-26121", "2026-12-04 17:20",
                "PYT-26121-C06, PYT-26121-C05",
                "Skipping Krabi, will stay on in Bangkok on our own.",
            ),
        )

    def test_the_refund_is_37858(self, result):
        assert result.cash.refund == Decimal("37858")

    def test_the_fee_is_1992_not_1993(self, result):
        """5% of 39,850 is exactly 1,992.50 and half-even sends it down."""
        exact = Decimal("39850") * Decimal("5") / Decimal("100")
        assert exact == Decimal("1992.5")
        assert result.cash.pyt_fee == Decimal("1992")

    def test_both_components_are_free_this_far_out(self, result):
        assert _charges(result) == {
            "PYT-26121-C05": Decimal("0"),
            "PYT-26121-C06": Decimal("0"),
        }
        assert result.supplier_charges == Decimal("0")

    def test_two_component_ids_in_one_request_are_both_read(self, result):
        assert set(result.cancelled_component_ids) == {
            "PYT-26121-C05", "PYT-26121-C06",
        }
        assert result.cancelled_value == Decimal("39850")

    def test_the_request_order_in_the_cancel_field_does_not_matter(
        self, snapshot, settings
    ):
        reversed_order = _run(
            snapshot, settings,
            _request(
                "WE-5b", "PYT-26121", "2026-12-04 17:20",
                "PYT-26121-C05,PYT-26121-C06", "same",
            ),
        )
        assert reversed_order.cash.refund == Decimal("37858")


class TestAllFiveAtOnce:
    """A single table of the five, so a regression shows up as one failure."""

    EXPECTED = [
        ("WE-1", "PYT-26102", "2026-12-03 11:00", "ALL", "cash", Decimal("20760")),
        ("WE-2", "PYT-26108", "2026-12-02 15:30", "PYT-26108-C06", "cash", Decimal("43529")),
        ("WE-3", "PYT-26114", "2026-12-05 10:10", "ALL", "credit", Decimal("39395")),
        ("WE-5", "PYT-26121", "2026-12-04 17:20",
         "PYT-26121-C06, PYT-26121-C05", "cash", Decimal("37858")),
    ]

    @pytest.mark.parametrize("rid, bid, when, cancel, option, expected", EXPECTED)
    def test_each_example_reproduces(
        self, snapshot, settings, rid, bid, when, cancel, option, expected
    ):
        result = _run(snapshot, settings, _request(rid, bid, when, cancel, "worked example"))
        settlement = result.credit if option == "credit" else result.cash
        assert settlement.refund == expected
        assert result.status in (Status.READY, Status.NEEDS_REVIEW)
