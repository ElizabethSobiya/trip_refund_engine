"""Request ordering and per-booking state.

Only one booking in the pack carries two requests, and both ask for everything,
so the pack exercises the duplicate path but never the partial-overlap path.
These tests build the overlap case by hand, because an agent will meet it the
first week the tool is live: a customer drops one hotel, then two days later
asks to cancel the rest.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from engine.models import CancellationRequest, Flag, PriorState, Status
from engine.quote import default_processed_at, quote, quote_all

from tests.conftest import ist


def _request(rid, bid, when, cancel, reason="test"):
    return CancellationRequest(
        request_id=rid, booking_id=bid, requested_at_ist=ist(when),
        cancel=cancel, reason=reason,
    )


class TestOrderedReplay:
    def test_the_queue_is_processed_in_request_time_order(self, snapshot, settings):
        results = quote_all(snapshot, settings)
        assert [r.request_id for r in results] == [
            f"CR-{9001 + i:04d}" for i in range(21)
        ]

    def test_shuffling_the_input_does_not_change_the_output(self, snapshot, settings):
        """Order comes from requested_at_ist, not from the order of the rows."""
        processed_at = default_processed_at(snapshot)
        forward = quote_all(snapshot, settings, processed_at=processed_at)
        backwards = quote_all(
            snapshot, settings, processed_at=processed_at,
            requests=tuple(reversed(snapshot.requests)),
        )
        assert [q.request_id for q in forward] == [q.request_id for q in backwards]
        assert [q.cash.refund for q in forward] == [q.cash.refund for q in backwards]

    def test_the_duplicate_is_only_detectable_because_order_is_enforced(
        self, snapshot, settings
    ):
        """Quote CR-9005 with no prior state and it is an ordinary cancellation."""
        standalone = quote(
            next(r for r in snapshot.requests if r.request_id == "CR-9005"),
            snapshot, settings, prior_state=None,
        )
        assert standalone.status is Status.READY
        assert standalone.cash.refund > Decimal("0")

        in_order = {q.request_id: q for q in quote_all(snapshot, settings)}
        assert in_order["CR-9005"].status is Status.DUPLICATE


class TestPartialOverlap:
    """A second request that covers some, but not all, of an earlier one."""

    BOOKING = "PYT-26121"  # fully paid, 1,00,640, nothing used

    @pytest.fixture
    def first(self, snapshot, settings):
        """Cancel the Krabi hotel and its transfer - worked example 5."""
        return quote(
            _request("OV-1", self.BOOKING, "2026-12-04 17:20",
                     "PYT-26121-C05, PYT-26121-C06"),
            snapshot, settings, processed_at=ist("2026-12-04 17:20"),
        )

    @pytest.fixture
    def second(self, snapshot, settings, first):
        """Then cancel the rest of the trip, re-listing one already-cancelled item."""
        prior = PriorState.empty(self.BOOKING).after(first, settings.prior_refund_option)
        return quote(
            _request("OV-2", self.BOOKING, "2026-12-06 09:00", "ALL"),
            snapshot, settings, prior_state=prior,
            processed_at=ist("2026-12-06 09:00"),
        )

    def test_the_first_request_behaves_as_the_worked_example(self, first):
        assert first.cash.refund == Decimal("37858")
        assert first.cash.pyt_fee == Decimal("1992")

    def test_the_second_request_is_an_overlap_not_a_duplicate(self, second):
        assert second.status is Status.READY
        assert second.has_flag(Flag.OVERLAPPING_REQUEST)
        assert second.duplicate_of is None

    def test_the_already_cancelled_items_are_excluded_from_the_second_request(
        self, second
    ):
        assert set(second.excluded_component_ids) == {
            "PYT-26121-C05", "PYT-26121-C06",
        }
        assert "PYT-26121-C05" not in second.cancelled_component_ids

    def test_they_are_not_charged_a_second_time(self, second):
        for component in second.components:
            if component.component_id in ("PYT-26121-C05", "PYT-26121-C06"):
                assert component.cancelled is False
                assert Flag.OVERLAPPING_REQUEST in component.flags
                assert "Already cancelled by an earlier request" in component.explanation

    def test_the_fee_is_charged_only_on_the_newly_cancelled_value(self, second):
        # 1,00,640 total less the 39,850 already cancelled
        assert second.cancelled_value == Decimal("60790")
        assert second.cash.pyt_fee == Decimal("3040")  # 5% of 60,790, half-even

    def test_retained_value_reaches_zero_once_everything_is_cancelled(self, second):
        assert second.retained_value == Decimal("0")

    def test_the_earlier_refund_is_deducted_from_what_we_still_hold(self, second):
        assert second.refunds_already_issued == Decimal("37858")
        assert second.amount_paid == Decimal("100640")

    def test_the_two_requests_together_never_refund_more_than_was_paid(
        self, first, second
    ):
        assert first.cash.refund + second.cash.refund <= Decimal("100640")

    def test_the_earlier_fee_and_charges_are_carried_forward(self, second):
        assert second.prior_charges_and_fees == Decimal("1992")  # fee, charges were 0

    def test_the_trace_tells_the_agent_what_was_skipped(self, second):
        detail = " ".join(step.detail for step in second.trace)
        assert "already cancelled by an earlier request" in detail.lower()


class TestFullDuplicateByHand:
    def test_repeating_an_identical_request_settles_nothing_twice(
        self, snapshot, settings
    ):
        first = quote(
            _request("DUP-1", "PYT-26121", "2026-12-04 17:20", "PYT-26121-C06"),
            snapshot, settings, processed_at=ist("2026-12-04 17:20"),
        )
        prior = PriorState.empty("PYT-26121").after(first, settings.prior_refund_option)
        second = quote(
            _request("DUP-2", "PYT-26121", "2026-12-04 17:25", "PYT-26121-C06"),
            snapshot, settings, prior_state=prior,
            processed_at=ist("2026-12-04 17:25"),
        )
        assert second.status is Status.DUPLICATE
        assert second.duplicate_of == "DUP-1"
        assert second.cash.refund == Decimal("0")
        assert second.cash.pyt_fee == Decimal("0")

    def test_a_duplicate_does_not_advance_the_booking_state(self, snapshot, settings):
        """So a third identical request still points at the original."""
        first = quote(
            _request("DUP-1", "PYT-26121", "2026-12-04 17:20", "PYT-26121-C06"),
            snapshot, settings, processed_at=ist("2026-12-04 17:20"),
        )
        prior = PriorState.empty("PYT-26121").after(first, settings.prior_refund_option)
        second = quote(
            _request("DUP-2", "PYT-26121", "2026-12-04 17:25", "PYT-26121-C06"),
            snapshot, settings, prior_state=prior,
        )
        after_second = prior.after(second, settings.prior_refund_option)
        assert after_second.refunds_issued == prior.refunds_issued
        assert after_second.fees_levied == prior.fees_levied
        third = quote(
            _request("DUP-3", "PYT-26121", "2026-12-04 17:30", "PYT-26121-C06"),
            snapshot, settings, prior_state=after_second,
        )
        assert third.duplicate_of == "DUP-1"


class TestInvalidRequests:
    def test_an_unknown_booking_is_invalid(self, snapshot, settings):
        result = quote(
            _request("BAD-1", "PYT-99999", "2026-12-04 17:20", "ALL"),
            snapshot, settings,
        )
        assert result.status is Status.INVALID
        assert "does not exist" in result.errors[0]

    def test_an_unknown_component_is_invalid(self, snapshot, settings):
        result = quote(
            _request("BAD-2", "PYT-26121", "2026-12-04 17:20", "PYT-26121-C99"),
            snapshot, settings,
        )
        assert result.status is Status.INVALID
        assert "PYT-26121-C99" in result.errors[0]

    def test_a_component_from_another_booking_is_invalid(self, snapshot, settings):
        result = quote(
            _request("BAD-3", "PYT-26121", "2026-12-04 17:20", "PYT-26102-C01"),
            snapshot, settings,
        )
        assert result.status is Status.INVALID
        assert "belongs to" in result.errors[0]

    def test_an_invalid_request_settles_nothing(self, snapshot, settings):
        result = quote(
            _request("BAD-4", "PYT-99999", "2026-12-04 17:20", "ALL"),
            snapshot, settings,
        )
        assert result.cash.refund == Decimal("0")
        assert result.cash.balance_due == Decimal("0")
        assert result.components == ()

    def test_an_invalid_request_does_not_advance_the_booking_state(
        self, snapshot, settings
    ):
        result = quote(
            _request("BAD-5", "PYT-99999", "2026-12-04 17:20", "ALL"),
            snapshot, settings,
        )
        prior = PriorState.empty("PYT-99999")
        assert prior.after(result) == prior
