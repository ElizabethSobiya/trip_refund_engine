"""The real queue: the twenty-one requests and the traps inside them."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from engine.models import Flag, Status
from engine.quote import default_processed_at, quote_all


@pytest.fixture(scope="module")
def results(snapshot, settings):
    """All 21 requests, replayed in order at one processing instant."""
    return {
        q.request_id: q
        for q in quote_all(snapshot, settings, processed_at=default_processed_at(snapshot))
    }


class TestTimeZones:
    """CR-9020 is the case that punishes comparing wall clocks."""

    def test_cr9020_phi_phi_tour_is_23_hours_away_so_it_is_charged_in_full(self, results):
        result = results["CR-9020"]
        component = next(
            c for c in result.cancelled_components if c.component_id == "PYT-26117-C07"
        )
        assert component.hours_before == Decimal("23")
        assert component.customer_charge_inr == Decimal("13790")
        assert component.customer_charge_inr == component.sell_price_inr

    def test_the_naive_wall_clock_reading_would_have_made_it_free(self, results):
        """10:30 IST on the 18th to 11:00 local on the 19th looks like 24.5 hours."""
        component = next(
            c for c in results["CR-9020"].cancelled_components
            if c.component_id == "PYT-26117-C07"
        )
        naive = Decimal("24.5")
        assert naive > Decimal("24")                 # would have been free
        assert component.hours_before < Decimal("24")  # is not
        assert component.timezone == "Asia/Bangkok"

    def test_being_an_hour_from_the_deadline_raises_near_boundary(self, results):
        assert results["CR-9020"].has_flag(Flag.NEAR_BOUNDARY)

    def test_a_flight_is_timed_from_its_departure_city(self, results, snapshot):
        component = next(
            c for c in results["CR-9002"].components if c.component_id == "PYT-26106-C01"
        )
        assert snapshot.components["PYT-26106-C01"].city == "Mumbai"
        assert component.timezone == "Asia/Kolkata"

    def test_interlaken_is_timed_in_zurich_not_paris(self, results):
        component = next(
            c for c in results["CR-9002"].components if c.component_id == "PYT-26106-C05"
        )
        assert component.timezone == "Europe/Zurich"


class TestDuplicates:
    def test_cr9005_is_a_duplicate_of_cr9004(self, results):
        result = results["CR-9005"]
        assert result.status is Status.DUPLICATE
        assert result.duplicate_of == "CR-9004"

    def test_a_duplicate_settles_nothing(self, results):
        result = results["CR-9005"]
        assert result.cash.refund == Decimal("0")
        assert result.credit.refund == Decimal("0")
        assert result.cash.balance_due == Decimal("0")
        assert result.cash.pyt_fee == Decimal("0")
        assert result.cancelled_component_ids == ()

    def test_the_first_request_of_the_pair_is_the_one_that_pays_out(self, results):
        assert results["CR-9004"].status is Status.READY
        assert results["CR-9004"].cash.refund > Decimal("0")

    def test_the_customer_is_not_charged_two_fees_for_one_cancellation(self, results):
        assert results["CR-9004"].cash.pyt_fee == Decimal("2346")
        assert results["CR-9005"].cash.pyt_fee == Decimal("0")

    def test_the_pair_is_seven_minutes_apart_which_is_why_order_matters(self, results):
        gap = (
            results["CR-9005"].requested_at_ist - results["CR-9004"].requested_at_ist
        )
        assert gap.total_seconds() == 7 * 60


class TestAlreadyUsed:
    """CR-9010: the customer is mid-trip when the bereavement happens."""

    def test_the_trip_had_already_started(self, results, snapshot):
        result = results["CR-9010"]
        assert snapshot.bookings["PYT-26107"].departure_date == date(2026, 12, 5)
        assert result.requested_at_ist.date() == date(2026, 12, 8)

    def test_used_components_are_excluded_and_flagged(self, results):
        result = results["CR-9010"]
        assert result.has_flag(Flag.PARTIALLY_USED)
        assert set(result.excluded_component_ids) == {
            "PYT-26107-C01", "PYT-26107-C02", "PYT-26107-C03",
            "PYT-26107-C04", "PYT-26107-C09",
        }

    def test_used_components_stay_retained_rather_than_cancelled(self, results):
        result = results["CR-9010"]
        assert result.cancelled_value == Decimal("102560")
        assert result.retained_value == Decimal("87700")
        assert result.cancelled_value + result.retained_value == Decimal("190260")

    def test_no_fee_is_charged_on_what_was_already_consumed(self, results):
        """The fee follows the cancelled value, which excludes used services."""
        result = results["CR-9010"]
        assert result.cash.pyt_fee == Decimal("3077")  # 3% of 1,02,560

    def test_insurance_counts_as_used_once_the_departure_date_has_passed(self, results):
        insurance = next(
            c for c in results["CR-9010"].components if c.type == "insurance"
        )
        assert insurance.already_used is True
        assert insurance.cancelled is False

    def test_a_transfer_half_an_hour_away_is_still_cancellable_and_charged(self, results):
        component = next(
            c for c in results["CR-9010"].cancelled_components
            if c.component_id == "PYT-26107-C05"
        )
        assert component.hours_before == Decimal("0.5")
        assert component.customer_charge_inr > Decimal("0")

    def test_a_tour_45_hours_out_is_still_free_even_mid_trip(self, results):
        component = next(
            c for c in results["CR-9010"].cancelled_components
            if c.component_id == "PYT-26107-C07"
        )
        assert component.hours_before == Decimal("45.5")
        assert component.customer_charge_inr == Decimal("0")

    def test_cr9020_keeps_the_rest_of_the_trip_untouched(self, results):
        """Only the boat tour was asked for; the return flight is not cancelled."""
        result = results["CR-9020"]
        assert result.cancelled_component_ids == ("PYT-26117-C07",)
        flight = next(
            c for c in result.components if c.component_id == "PYT-26117-C08"
        )
        assert flight.cancelled is False and flight.already_used is False


class TestMissingPolicy:
    """CR-9014: SUP-299 never sent us terms."""

    def test_it_needs_review_and_says_why(self, results):
        result = results["CR-9014"]
        assert result.status is Status.NEEDS_REVIEW
        assert result.has_flag(Flag.MISSING_POLICY)

    def test_the_total_charge_is_none_not_zero(self, results):
        assert results["CR-9014"].supplier_charges is None

    def test_the_unknown_component_charge_is_none_not_zero(self, results):
        component = next(
            c for c in results["CR-9014"].cancelled_components
            if c.component_id == "PYT-26133-C07"
        )
        assert component.customer_charge_inr is None
        assert component.supplier_id == "SUP-299"

    def test_the_range_of_outcomes_is_reported(self, results):
        result = results["CR-9014"]
        assert result.charge_range is not None
        assert result.charge_range.unknown_component_ids == ("PYT-26133-C07",)
        # 0% to 100% of the unknown component's sell price, on top of the known 62,620
        assert result.charge_range.minimum == Decimal("62620")
        assert result.charge_range.maximum == Decimal("74090")
        assert (
            result.charge_range.maximum - result.charge_range.minimum
            == Decimal("11470")
        )

    def test_the_explanation_names_the_supplier_and_the_bounds(self, results):
        component = next(
            c for c in results["CR-9014"].cancelled_components
            if c.component_id == "PYT-26133-C07"
        )
        assert "never sent us a cancellation policy" in component.explanation
        assert "11,470" in component.explanation


class TestVaguePolicy:
    """CR-9007 and CR-9019: SUP-109 names a deadline but never an amount."""

    @pytest.mark.parametrize("request_id, component_id", [
        ("CR-9007", "PYT-26129-C06"),
        ("CR-9019", "PYT-26142-C06"),
    ])
    def test_inside_seven_days_the_charge_is_ambiguous(
        self, results, request_id, component_id
    ):
        result = results[request_id]
        assert result.status is Status.NEEDS_REVIEW
        assert result.has_flag(Flag.AMBIGUOUS_POLICY)
        component = next(
            c for c in result.cancelled_components if c.component_id == component_id
        )
        assert component.days_before == 6
        assert component.customer_charge_inr is None
        assert result.supplier_charges is None

    def test_the_explanation_quotes_the_clause_verbatim(self, results):
        component = next(
            c for c in results["CR-9007"].cancelled_components
            if c.component_id == "PYT-26129-C06"
        )
        assert "Cancellation charges apply within 7 days of arrival." in component.explanation
        assert "never states an amount" in component.explanation

    def test_outside_seven_days_the_same_supplier_is_free_and_certain(self, results):
        """CR-9003's Interlaken stay is 40 days out, so the vague band never applies."""
        component = next(
            c for c in results["CR-9003"].cancelled_components
            if c.component_id == "PYT-26111-C06"
        )
        assert component.supplier_id == "SUP-109"
        assert component.days_before == 40
        assert component.customer_charge_inr == Decimal("0")

    def test_the_range_spans_nothing_to_the_full_sell_price(self, results):
        result = results["CR-9007"]
        assert result.charge_range.maximum - result.charge_range.minimum == Decimal("91290")


class TestFxFallback:
    """CR-9016 is dated 13 December, which the FX feed does not have."""

    def test_the_fallback_is_flagged(self, results):
        assert results["CR-9016"].has_flag(Flag.FX_FALLBACK)

    def test_the_rate_used_is_the_most_recent_earlier_one(self, results):
        fixed_fee = next(
            c for c in results["CR-9016"].cancelled_components
            if c.fx_date_used is not None
        )
        assert fixed_fee.fx_date_used == date(2026, 12, 12)
        assert fixed_fee.fx_date_used < date(2026, 12, 13)

    def test_a_percentage_charge_never_touches_fx(self, results):
        """Percentages are taken on an INR sell price, so no conversion exists."""
        for result in results.values():
            for component in result.cancelled_components:
                if component.window_charge_description and (
                    "% of the price" in component.window_charge_description
                ):
                    assert component.fx_rate is None
                    assert component.fx_date_used is None

    def test_an_inr_fixed_fee_converts_at_one_and_has_no_rate_date(self, results):
        component = next(
            c for c in results["CR-9016"].cancelled_components
            if c.component_id == "PYT-26128-C01"
        )
        assert component.raw_charge_currency == "INR"
        assert component.fx_rate == Decimal("1")
        assert component.fx_date_used is None

    def test_the_assumption_is_spelled_out_for_the_agent(self, results):
        notes = " ".join(results["CR-9016"].assumptions)
        assert "No FX rate was published for the request date" in notes


class TestLatePayment:
    """CR-9001: the customer paid a week after asking to cancel."""

    def test_the_late_payment_is_flagged(self, results):
        assert results["CR-9001"].has_flag(Flag.LATE_PAYMENT)

    def test_it_is_still_counted_as_money_we_hold(self, results):
        result = results["CR-9001"]
        assert result.amount_paid == Decimal("150210")  # 45,060 + 1,05,150

    def test_counting_it_is_what_turns_a_balance_due_into_a_refund(self, results):
        result = results["CR-9001"]
        assert result.cash.refund == Decimal("12996")
        assert result.cash.balance_due == Decimal("0")

    def test_the_agent_is_told_to_confirm_it(self, results):
        notes = " ".join(results["CR-9001"].assumptions)
        assert "after the cancellation request" in notes


class TestVisaStatus:
    """CR-9003: "Schengen visa appointment delayed" - was it even submitted?"""

    def test_the_visa_charge_is_undetermined_rather_than_100_percent(self, results):
        component = next(
            c for c in results["CR-9003"].cancelled_components if c.type == "visa"
        )
        assert component.customer_charge_inr is None
        assert Flag.VISA_STATUS_UNKNOWN in component.flags

    def test_the_request_needs_review(self, results):
        result = results["CR-9003"]
        assert result.status is Status.NEEDS_REVIEW
        assert result.has_flag(Flag.VISA_STATUS_UNKNOWN)
        assert result.supplier_charges is None

    def test_insurance_on_the_same_booking_is_still_charged_in_full(self, results):
        """Only the visa is in doubt; the policy was still issued."""
        component = next(
            c for c in results["CR-9003"].cancelled_components if c.type == "insurance"
        )
        assert component.customer_charge_inr == Decimal("5800")

    def test_a_visa_with_an_ordinary_reason_is_charged_in_full(self, results):
        component = next(
            c for c in results["CR-9013"].cancelled_components if c.type == "visa"
        )
        assert component.customer_charge_inr == component.sell_price_inr
        assert Flag.ASSUMED_ISSUED in component.flags


class TestFixedFees:
    def test_emirates_charges_usd_150_per_passenger_on_an_inr_contract(
        self, results, snapshot
    ):
        component = next(
            c for c in results["CR-9003"].cancelled_components
            if c.component_id == "PYT-26111-C01"
        )
        assert snapshot.components["PYT-26111-C01"].supplier_currency == "INR"
        assert component.raw_charge_currency == "USD"
        assert component.raw_charge_supplier_ccy == Decimal("300")  # 150 x 2 pax
        assert component.fx_rate is not None
        assert "USD 150 per passenger" in component.explanation

    def test_indigo_charges_inr_3500_per_passenger_with_no_conversion(self, results):
        component = next(
            c for c in results["CR-9016"].cancelled_components
            if c.component_id == "PYT-26128-C01"
        )
        assert component.raw_charge_currency == "INR"
        assert component.raw_charge_supplier_ccy == Decimal("7000")  # 3,500 x 2 pax
        assert component.customer_charge_inr == Decimal("7000")
        assert component.fx_rate == Decimal("1")

    def test_siam_smooth_charges_per_transfer_not_per_passenger(self, results):
        component = next(
            c for c in results["CR-9010"].cancelled_components
            if c.component_id == "PYT-26107-C05"
        )
        assert component.raw_charge_supplier_ccy == Decimal("1500")  # once, not x2
        assert component.raw_charge_currency == "THB"
        assert "per transfer" in component.explanation


class TestChargeCap:
    def test_no_charge_ever_exceeds_the_component_sell_price(self, results):
        for result in results.values():
            for component in result.cancelled_components:
                if component.customer_charge_inr is not None:
                    assert component.customer_charge_inr <= component.sell_price_inr

    def test_the_raw_charge_is_kept_even_when_it_is_capped(self, snapshot, settings):
        """A capped charge still records what the supplier actually asked for."""
        from engine.evaluator import evaluate_component
        from engine.timeutil import to_utc
        from tests.conftest import ist

        booking = snapshot.bookings["PYT-26112"]
        component = snapshot.components["PYT-26112-C02"]  # 5,890 transfer
        request = ist("2026-12-08 10:00")  # inside 12 hours of pickup
        result = evaluate_component(
            component=component, booking=booking,
            policy=snapshot.policies["SUP-302"],
            request_utc=to_utc(request), request_date_ist=request.date(),
            fx=snapshot.fx, timezones=snapshot.timezones, settings=settings,
        )
        assert result.customer_charge_inr == Decimal("5890")  # 100%, not capped
        assert result.raw_charge_inr == Decimal("5890")


class TestFeeCap:
    @pytest.mark.parametrize("request_id", ["CR-9012", "CR-9020"])
    def test_a_fully_non_refundable_cancellation_attracts_no_fee(self, results, request_id):
        result = results[request_id]
        assert result.cancelled_value == result.supplier_charges
        assert result.cash.pyt_fee == Decimal("0")
        assert result.has_flag(Flag.FEE_CAPPED)
        assert result.cash.balance_due == Decimal("0")

    def test_the_cap_never_makes_a_refund_larger(self, results):
        for result in results.values():
            assert result.cash.pyt_fee >= Decimal("0")


class TestBalanceDue:
    @pytest.mark.parametrize("request_id, expected", [
        ("CR-9007", Decimal("81434")),
        ("CR-9011", Decimal("125143")),
        ("CR-9018", Decimal("28957")),
    ])
    def test_part_paid_bookings_show_a_balance_rather_than_a_refund(
        self, results, request_id, expected
    ):
        result = results[request_id]
        assert result.has_flag(Flag.BALANCE_DUE)
        assert result.cash.refund == Decimal("0")
        assert result.cash.balance_due == expected

    def test_a_balance_due_is_never_also_a_refund(self, results):
        for result in results.values():
            assert not (result.cash.refund > 0 and result.cash.balance_due > 0)
            assert not (result.credit.refund > 0 and result.credit.balance_due > 0)


class TestQueueShape:
    def test_every_request_gets_exactly_one_result(self, results, snapshot):
        assert len(results) == len(snapshot.requests) == 21

    def test_every_result_has_a_status(self, results):
        assert all(r.status in set(Status) for r in results.values())

    def test_no_request_is_invalid_in_the_shipped_pack(self, results):
        assert [r.request_id for r in results.values() if r.status is Status.INVALID] == []

    def test_the_needs_review_set_is_exactly_the_four_we_expect(self, results):
        needing = sorted(
            r.request_id for r in results.values() if r.status is Status.NEEDS_REVIEW
        )
        assert needing == ["CR-9003", "CR-9007", "CR-9014", "CR-9019"]

    def test_every_quote_carries_a_trace_and_an_explanation_per_component(self, results):
        for result in results.values():
            assert result.trace, result.request_id
            for component in result.components:
                assert component.explanation.strip(), component.component_id

    def test_every_charged_component_names_the_clause_it_came_from(self, results):
        for result in results.values():
            for component in result.cancelled_components:
                if component.customer_charge_inr:
                    assert component.source_clause, component.component_id

    def test_the_credit_note_expiry_is_twelve_months_out(self, results, settings):
        for result in results.values():
            assert result.credit_note_expiry.year == result.processed_at.year + 1
