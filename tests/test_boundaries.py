"""Boundary wording, and the calendar-day cases that hours cannot express.

Rule of reading, applied throughout config/policies.yaml:

  "until X" / "up to X" / "X or more" / "at least X"  -> exactly X is free
  "more than X"                                       -> exactly X is charged
  "within X"                                          -> strictly under X is
                                                         charged, unless the
                                                         text pairs it with
                                                         "more than X"

The last clause is why SUP-404 (Lufthansa) differs from everyone else: its text
says "more than 24 hours ... Within 24 hours", so 24.0 exactly is charged.
"""

from __future__ import annotations

from datetime import date, time
from decimal import Decimal

import pytest

from engine.evaluator import evaluate_component, select_window, window_matches
from engine.models import Booking, Component, Flag
from engine.timeutil import local_service_datetime, to_utc

from tests.conftest import ist


class TestExactlyOnTheBoundary:
    @pytest.mark.parametrize("supplier_id, hours, free", [
        # "Full refund if cancelled at least 24 hours before" -> 24 is free
        ("SUP-201", Decimal("24"), True),
        ("SUP-201", Decimal("23.99"), False),
        # "free of charge up to 72 hours before" -> 72 is free
        ("SUP-104", Decimal("72"), True),
        ("SUP-104", Decimal("71.99"), False),
        # "Free cancellation up to 48 hours before" -> 48 is free
        ("SUP-204", Decimal("48"), True),
        ("SUP-204", Decimal("47.99"), False),
        # "Free cancellation until 12 hours before" -> 12 is free
        ("SUP-302", Decimal("12"), True),
        ("SUP-302", Decimal("11.99"), False),
        # "Free cancellation up to 72 hours before departure" -> 72 is free
        ("SUP-405", Decimal("72"), True),
        ("SUP-405", Decimal("71.99"), False),
        # "Fully refundable if cancelled MORE THAN 24 hours before" -> 24 is CHARGED
        ("SUP-404", Decimal("24"), False),
        ("SUP-404", Decimal("24.01"), True),
    ])
    def test_hour_boundaries(self, snapshot, supplier_id, hours, free):
        window = select_window(snapshot.policies[supplier_id], hours, 0)
        assert window is not None
        assert (window.charge_type.value == "NONE") is free

    @pytest.mark.parametrize("supplier_id, days, free", [
        # "Free cancellation until 3 days before check-in" -> 3 is free
        ("SUP-101", 3, True),
        ("SUP-101", 2, False),
        # "No charge if cancelled 10 or more days before" -> 10 is free
        ("SUP-103", 10, True),
        ("SUP-103", 9, False),
        # "Free cancellation until 14 days before arrival" -> 14 is free
        ("SUP-108", 14, True),
        ("SUP-108", 13, False),
        # "Free cancellation up to 5 days before check-in" -> 5 is free
        ("SUP-107", 5, True),
        ("SUP-107", 4, False),
        # "Free cancellation until 2 days before check-in" -> 2 is free
        ("SUP-110", 2, True),
        ("SUP-110", 1, False),
        # "No charge if cancelled at least 1 day before" -> 1 is free, 0 is not
        ("SUP-303", 1, True),
        ("SUP-303", 0, False),
        # "Cancellations MORE THAN 7 days prior: no charge" -> 7 is charged (50%)
        ("SUP-102", 8, True),
        ("SUP-102", 7, False),
    ])
    def test_day_boundaries(self, snapshot, supplier_id, days, free):
        window = select_window(snapshot.policies[supplier_id], Decimal("0"), days)
        assert window is not None
        assert (window.charge_type.value == "NONE") is free

    def test_the_patong_middle_band_is_inclusive_at_both_ends(self, snapshot):
        """"between 7 and 3 days prior: 50%" -> both 7 and 3 are 50%."""
        policy = snapshot.policies["SUP-102"]
        for days in (3, 4, 5, 6, 7):
            window = select_window(policy, Decimal("0"), days)
            assert window.value == Decimal("50"), days
        assert select_window(policy, Decimal("0"), 2).value == Decimal("100")
        assert select_window(policy, Decimal("0"), 8).charge_type.value == "NONE"

    def test_the_ao_nang_middle_band_covers_five_to_nine(self, snapshot):
        policy = snapshot.policies["SUP-103"]
        for days in (5, 6, 7, 8, 9):
            assert select_window(policy, Decimal("0"), days).value == Decimal("50"), days
        assert select_window(policy, Decimal("0"), 4).value == Decimal("100")
        assert select_window(policy, Decimal("0"), 10).charge_type.value == "NONE"

    def test_the_rive_gauche_middle_band_covers_seven_to_thirteen(self, snapshot):
        policy = snapshot.policies["SUP-108"]
        for days in (7, 8, 12, 13):
            assert select_window(policy, Decimal("0"), days).value == Decimal("30"), days
        assert select_window(policy, Decimal("0"), 6).value == Decimal("100")

    def test_every_policy_places_every_plausible_measurement(self, snapshot):
        """No measurement an agent could meet should fall through the windows."""
        for policy in snapshot.policies.values():
            for days in range(-5, 60):
                hours = Decimal(days) * 24
                assert select_window(policy, hours, days) is not None, (
                    policy.supplier_id, days
                )


class TestCalendarDaysNotHours:
    """A calendar day is a date difference, not a 24-hour stopwatch."""

    def _bali_transfer(self, snapshot):
        return snapshot.components["PYT-26122-C05"]  # SUP-303, Seminyak, 7 Jan 12:00

    def test_a_nine_hour_gap_across_midnight_is_one_day_before_and_free(
        self, snapshot, settings
    ):
        """The Bali Island Drivers case.

        A transfer at 09:00 local on the 5th, cancelled at 23:30 local on the
        4th, has under ten hours of real time left - but it is one calendar day
        before, which is what SUP-303's "at least 1 day before" asks for. Free.
        """
        booking = Booking(
            booking_id="T-1", customer="Test", booking_date="2026-11-01",
            departure_date="2027-01-01", return_date="2027-01-10",
            destination="Bali", travellers=2, total_value_inr="10000",
        )
        component = Component(
            component_id="T-1-C01", booking_id="T-1", type="transfer",
            description="Arrival transfer, Ubud", supplier_id="SUP-303",
            supplier_name="Bali Island Drivers", city="Ubud",
            service_date="2027-01-05", service_time_local="09:00",
            supplier_cost="35", supplier_currency="USD", sell_price_inr="3680",
        )
        request = ist("2027-01-04 21:00")  # 23:30 in Makassar on the 4th
        result = evaluate_component(
            component=component, booking=booking,
            policy=snapshot.policies["SUP-303"],
            request_utc=to_utc(request), request_date_ist=request.date(),
            fx=snapshot.fx, timezones=snapshot.timezones, settings=settings,
        )
        assert result.days_before == 1
        assert result.hours_before == Decimal("9.5")
        assert result.hours_before < Decimal("24")
        assert result.customer_charge_inr == Decimal("0")
        assert "1 day before" in result.explanation

    def test_the_same_transfer_cancelled_after_local_midnight_is_charged_in_full(
        self, snapshot, settings
    ):
        """Half an hour later in real terms, a whole calendar day in policy terms."""
        booking = Booking(
            booking_id="T-1", customer="Test", booking_date="2026-11-01",
            departure_date="2027-01-01", return_date="2027-01-10",
            destination="Bali", travellers=2, total_value_inr="10000",
        )
        component = Component(
            component_id="T-1-C01", booking_id="T-1", type="transfer",
            description="Arrival transfer, Ubud", supplier_id="SUP-303",
            supplier_name="Bali Island Drivers", city="Ubud",
            service_date="2027-01-05", service_time_local="09:00",
            supplier_cost="35", supplier_currency="USD", sell_price_inr="3680",
        )
        request = ist("2027-01-04 22:00")  # 00:30 in Makassar on the 5th
        result = evaluate_component(
            component=component, booking=booking,
            policy=snapshot.policies["SUP-303"],
            request_utc=to_utc(request), request_date_ist=request.date(),
            fx=snapshot.fx, timezones=snapshot.timezones, settings=settings,
        )
        assert result.days_before == 0
        assert result.customer_charge_inr == Decimal("3680")
        assert Flag.NEAR_BOUNDARY in result.flags

    def test_an_hours_policy_would_have_charged_in_both_cases(self, snapshot):
        """Showing the two bases genuinely disagree, so the choice matters."""
        hours_policy = snapshot.policies["SUP-201"]  # 24-hour rule
        assert select_window(hours_policy, Decimal("9.5"), 1).value == Decimal("100")
        assert select_window(hours_policy, Decimal("10.5"), 0).value == Decimal("100")
        days_policy = snapshot.policies["SUP-303"]
        assert select_window(days_policy, Decimal("9.5"), 1).charge_type.value == "NONE"


class TestWindowMatching:
    def test_anytime_matches_anything(self, snapshot):
        window = snapshot.policies["SUP-106"].windows[0]
        for hours in ("-100", "0", "1000"):
            assert window_matches(window, Decimal(hours), 0)

    def test_before_departure_matches_anything_that_reaches_it(self, snapshot):
        window = snapshot.policies["SUP-403"].windows[0]
        assert window_matches(window, Decimal("0.1"), 0)
        assert window_matches(window, Decimal("1000"), 40)


class TestNearBoundary:
    @pytest.mark.parametrize("hours, flagged", [
        ("26.5", False),
        ("26", True),    # 2 hours before the 24-hour edge
        ("24", True),
        ("22", True),
        ("21.9", False),
    ])
    def test_the_two_hour_window_around_a_24_hour_deadline(
        self, snapshot, settings, hours, flagged
    ):
        from engine.evaluator import near_boundary
        request = ist("2026-12-10 10:00")
        assert near_boundary(
            snapshot.policies["SUP-201"], Decimal(hours), 1,
            to_utc(request), snapshot.timezones.zone("Phuket"),
            settings.near_boundary_hours,
        ) is flagged
