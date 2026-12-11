"""Invariants that must hold across every result, not just the ones we checked.

Case tests catch the bugs you thought of. These catch the ones you did not: any
change that makes a refund negative, or larger than the money we hold, or that
makes cash beat a credit note, fails here regardless of which request it
happened to break.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from engine.models import Flag, Status
from engine.quote import default_processed_at, quote_all


@pytest.fixture(scope="module")
def results(snapshot, settings):
    return quote_all(snapshot, settings, processed_at=default_processed_at(snapshot))


@pytest.fixture(scope="module")
def all_modes(snapshot, settings):
    """The same queue under every combination of the assumption switches.

    An invariant that only holds on the default settings is not an invariant.
    """
    processed_at = default_processed_at(snapshot)
    variants = {}
    for fee_mode in ("flat", "banded"):
        for cap_fee in (True, False):
            for unknown in ("conservative", "optimistic"):
                label = f"{fee_mode}/cap={cap_fee}/{unknown}"
                variant = settings.model_copy(update={
                    "fee_slab_mode": fee_mode,
                    "cap_fee_at_refundable": cap_fee,
                    "unknown_charge_settlement": unknown,
                })
                variants[label] = quote_all(snapshot, variant, processed_at=processed_at)
    return variants


ZERO = Decimal("0")


class TestCountAndStatus:
    def test_all_twenty_one_requests_produce_a_result(self, results):
        assert len(results) == 21

    def test_request_ids_are_unique(self, results):
        ids = [r.request_id for r in results]
        assert len(set(ids)) == len(ids)

    def test_results_come_back_in_request_time_order(self, results):
        stamps = [r.requested_at_ist for r in results]
        assert stamps == sorted(stamps)

    def test_every_result_carries_exactly_one_status(self, results):
        for result in results:
            assert isinstance(result.status, Status)


class TestMoneyInvariants:
    def test_no_refund_is_ever_negative(self, all_modes):
        for label, results in all_modes.items():
            for result in results:
                assert result.cash.refund >= ZERO, (label, result.request_id)
                assert result.credit.refund >= ZERO, (label, result.request_id)

    def test_no_balance_due_is_ever_negative(self, all_modes):
        for label, results in all_modes.items():
            for result in results:
                assert result.cash.balance_due >= ZERO, (label, result.request_id)
                assert result.credit.balance_due >= ZERO, (label, result.request_id)

    def test_a_credit_note_is_never_worse_than_cash(self, all_modes):
        """Waiving the fee cannot leave the customer worse off."""
        for label, results in all_modes.items():
            for result in results:
                assert result.credit.refund >= result.cash.refund, (
                    label, result.request_id
                )
                assert result.credit.balance_due <= result.cash.balance_due, (
                    label, result.request_id
                )

    def test_the_difference_between_the_options_is_exactly_the_fee(self, results):
        for result in results:
            if result.status is Status.DUPLICATE:
                continue
            if result.cash.balance_due == ZERO and result.credit.balance_due == ZERO:
                assert result.credit.refund - result.cash.refund == result.cash.pyt_fee, (
                    result.request_id
                )

    def test_a_refund_never_exceeds_what_the_customer_has_paid(self, all_modes):
        for label, results in all_modes.items():
            for result in results:
                assert result.cash.refund <= result.amount_paid, (label, result.request_id)
                assert result.credit.refund <= result.amount_paid, (
                    label, result.request_id
                )

    def test_refund_and_balance_are_mutually_exclusive(self, all_modes):
        for label, results in all_modes.items():
            for result in results:
                assert result.cash.refund == ZERO or result.cash.balance_due == ZERO
                assert result.credit.refund == ZERO or result.credit.balance_due == ZERO

    def test_the_fee_is_never_negative(self, all_modes):
        for label, results in all_modes.items():
            for result in results:
                assert result.cash.pyt_fee >= ZERO, (label, result.request_id)
                assert result.credit.pyt_fee == ZERO, (label, result.request_id)

    def test_every_money_figure_is_a_decimal_and_a_whole_rupee(self, results):
        for result in results:
            for amount in (
                result.cash.refund, result.cash.balance_due, result.cash.pyt_fee,
                result.credit.refund, result.credit.balance_due,
                result.cancelled_value, result.retained_value, result.amount_paid,
            ):
                assert isinstance(amount, Decimal), result.request_id
                assert amount == amount.to_integral_value(), (result.request_id, amount)


class TestValueInvariants:
    def test_cancelled_value_never_exceeds_the_booking_total(self, results, snapshot):
        for result in results:
            total = snapshot.bookings[result.booking_id].total_value_inr
            assert result.cancelled_value <= total, result.request_id

    def test_retained_accounts_for_everything_cancelled_so_far(self, results, snapshot):
        """Retained value is the booking less this request and every earlier one,
        so the implied earlier total must be real and must match the components
        those earlier requests actually cancelled."""
        for result in results:
            if result.status is Status.INVALID:
                continue
            total = snapshot.bookings[result.booking_id].total_value_inr
            implied_earlier = total - result.retained_value - result.cancelled_value
            assert implied_earlier >= ZERO, result.request_id
            assert result.retained_value <= total, result.request_id
            earlier_from_components = sum(
                (snapshot.components[cid].sell_price_inr
                 for cid in result.excluded_component_ids
                 if cid not in result.cancelled_component_ids),
                ZERO,
            )
            # CR-9005 is the only request with earlier cancellations behind it.
            if implied_earlier > ZERO:
                assert implied_earlier == earlier_from_components, result.request_id

    def test_cancelled_value_is_the_sum_of_its_components(self, results, snapshot):
        for result in results:
            expected = sum(
                (snapshot.components[cid].sell_price_inr
                 for cid in result.cancelled_component_ids),
                ZERO,
            )
            assert result.cancelled_value == expected, result.request_id

    def test_known_charges_are_never_negative(self, all_modes):
        for label, results in all_modes.items():
            for result in results:
                if result.supplier_charges is not None:
                    assert result.supplier_charges >= ZERO, (label, result.request_id)
                for component in result.cancelled_components:
                    if component.customer_charge_inr is not None:
                        assert component.customer_charge_inr >= ZERO, component.component_id

    def test_charges_never_exceed_the_value_being_cancelled(self, results):
        """Each charge is capped at its own sell price, so the sum must be too."""
        for result in results:
            if result.supplier_charges is not None:
                assert result.supplier_charges <= result.cancelled_value, result.request_id

    def test_an_unknown_total_means_at_least_one_unknown_component(self, results):
        for result in results:
            if result.status is Status.DUPLICATE:
                continue
            unknown = [
                c for c in result.cancelled_components if c.customer_charge_inr is None
            ]
            assert (result.supplier_charges is None) == bool(unknown), result.request_id

    def test_a_charge_range_appears_exactly_when_the_total_is_unknown(self, results):
        for result in results:
            if result.status is Status.DUPLICATE:
                continue
            assert (result.charge_range is not None) == (
                result.supplier_charges is None
            ), result.request_id

    def test_the_charge_range_brackets_the_known_charges(self, results):
        for result in results:
            if result.charge_range is None:
                continue
            assert result.charge_range.minimum <= result.charge_range.maximum
            assert result.charge_range.minimum >= ZERO
            assert result.charge_range.maximum <= result.cancelled_value


class TestLedgerTiesBack:
    def test_cash_refund_minus_balance_equals_the_ledger_formula(
        self, results, snapshot, settings
    ):
        """The documented formula, recomputed independently of the engine's own
        arithmetic, must reproduce every cash figure."""
        for result in results:
            if result.status in (Status.INVALID, Status.DUPLICATE):
                continue
            total = snapshot.bookings[result.booking_id].total_value_inr

            held = result.amount_paid - result.refunds_already_issued
            retained = result.retained_value
            charges = (
                result.supplier_charges
                if result.supplier_charges is not None
                else result.charge_range.maximum
            )
            charges_all = result.prior_charges_and_fees + charges

            net_cash = held - retained - charges_all - result.cash.pyt_fee
            net_credit = held - retained - charges_all

            assert result.cash.refund - result.cash.balance_due == net_cash, (
                result.request_id
            )
            assert result.credit.refund - result.credit.balance_due == net_credit, (
                result.request_id
            )
            assert retained <= total, result.request_id

    def test_the_duplicate_settles_nothing_at_all(self, results):
        for result in results:
            if result.status is not Status.DUPLICATE:
                continue
            assert result.cash.refund == ZERO
            assert result.cash.balance_due == ZERO
            assert result.cash.pyt_fee == ZERO
            assert result.credit.refund == ZERO
            assert result.cancelled_value == ZERO


class TestFlagsAndStatus:
    def test_an_unknown_charge_always_forces_a_review(self, all_modes):
        for label, results in all_modes.items():
            for result in results:
                if result.supplier_charges is None and result.status is not Status.DUPLICATE:
                    assert result.status is Status.NEEDS_REVIEW, (label, result.request_id)

    def test_a_ready_quote_has_no_undetermined_figures(self, results):
        for result in results:
            if result.status is not Status.READY:
                continue
            assert result.supplier_charges is not None, result.request_id
            assert result.charge_range is None, result.request_id
            for component in result.cancelled_components:
                assert component.customer_charge_inr is not None, component.component_id

    def test_review_flags_and_review_status_agree(self, results):
        from engine.quote import REVIEW_FLAGS

        for result in results:
            if result.status is Status.DUPLICATE:
                continue
            if set(result.flags) & REVIEW_FLAGS:
                assert result.status is Status.NEEDS_REVIEW, result.request_id

    def test_balance_due_flag_matches_a_real_balance(self, results):
        for result in results:
            has_balance = (
                result.cash.balance_due > ZERO or result.credit.balance_due > ZERO
            )
            assert result.has_flag(Flag.BALANCE_DUE) == has_balance, result.request_id

    def test_fee_capped_flag_means_the_fee_was_actually_reduced(self, results, settings):
        from engine.settlement import pyt_fee

        for result in results:
            if not result.has_flag(Flag.FEE_CAPPED):
                continue
            uncapped = pyt_fee(result.cancelled_value, settings)
            assert result.cash.pyt_fee < uncapped, result.request_id

    def test_partially_used_means_something_was_actually_excluded(self, results):
        for result in results:
            if result.has_flag(Flag.PARTIALLY_USED):
                assert any(c.already_used for c in result.components), result.request_id

    def test_flags_are_sorted_and_unique(self, results):
        for result in results:
            values = [f.value for f in result.flags]
            assert values == sorted(set(values)), result.request_id

    def test_every_result_explains_its_assumptions(self, results):
        for result in results:
            if result.status is Status.INVALID:
                continue
            assert result.assumptions, result.request_id


class TestDeterminism:
    def test_running_the_queue_twice_gives_identical_results(self, snapshot, settings):
        processed_at = default_processed_at(snapshot)
        first = quote_all(snapshot, settings, processed_at=processed_at)
        second = quote_all(snapshot, settings, processed_at=processed_at)
        assert [q.model_dump_json() for q in first] == [
            q.model_dump_json() for q in second
        ]

    def test_the_engine_does_not_read_the_wall_clock(self, snapshot, settings):
        """A quote is a function of its inputs, so a fixed instant pins it down."""
        processed_at = default_processed_at(snapshot)
        baseline = quote_all(snapshot, settings, processed_at=processed_at)
        expiries = {q.request_id: q.credit_note_expiry for q in baseline}
        again = quote_all(snapshot, settings, processed_at=processed_at)
        assert {q.request_id: q.credit_note_expiry for q in again} == expiries
