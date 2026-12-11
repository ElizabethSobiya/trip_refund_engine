"""Load-time validation: the checks, and what the real data trips."""

from __future__ import annotations

from decimal import Decimal

import pytest

from engine.models import Basis, ChargeType, PolicyWindow, SupplierPolicy
from engine.validation import ValidationReport, validate_policy_windows


def _policy(*windows, supplier_id="SUP-TEST", confidence="CLEAR"):
    return SupplierPolicy(
        supplier_id=supplier_id,
        name="Test",
        type="hotel",
        windows=tuple(windows),
        confidence=confidence,
    )


def _window(**kwargs):
    kwargs.setdefault("source_clause", "test clause")
    return PolicyWindow(**kwargs)


def _check(policy):
    report = ValidationReport()
    validate_policy_windows(policy, report)
    return report


class TestWindowCoverage:
    def test_a_clean_two_window_policy_passes(self):
        policy = _policy(
            _window(basis="CALENDAR_DAYS", min_before="3", charge_type="NONE"),
            _window(basis="CALENDAR_DAYS", max_before="3", charge_type="PERCENT", value="100"),
        )
        assert _check(policy).ok

    def test_overlapping_windows_are_an_error(self):
        policy = _policy(
            _window(basis="HOURS", min_before="24", charge_type="NONE"),
            _window(basis="HOURS", max_before="48", charge_type="PERCENT", value="100"),
        )
        report = _check(policy)
        assert not report.ok
        assert "overlap" in report.errors[0].message

    def test_a_gap_in_the_middle_is_an_error(self):
        policy = _policy(
            _window(basis="HOURS", min_before="72", charge_type="NONE"),
            _window(basis="HOURS", max_before="24", charge_type="PERCENT", value="100"),
        )
        report = _check(policy)
        assert not report.ok
        assert "gap" in report.errors[0].message

    def test_an_uncovered_tail_is_an_error(self):
        policy = _policy(
            _window(basis="HOURS", min_before="24", charge_type="NONE"),
        )
        report = _check(policy)
        assert not report.ok
        assert "below" in report.errors[0].message

    def test_day_windows_are_judged_on_the_integer_axis(self):
        """SUP-103 writes "5 to 9" and "10 or more". No whole day is missed."""
        policy = _policy(
            _window(basis="CALENDAR_DAYS", min_before="10", charge_type="NONE"),
            _window(
                basis="CALENDAR_DAYS", min_before="5", max_before="9",
                max_inclusive=True, charge_type="PERCENT", value="50",
            ),
            _window(basis="CALENDAR_DAYS", max_before="5", charge_type="PERCENT", value="100"),
        )
        assert _check(policy).ok

    def test_the_same_shape_in_hours_would_leave_a_real_gap(self):
        """Hours are continuous, so 9 to 10 is a genuine hole."""
        policy = _policy(
            _window(basis="HOURS", min_before="10", charge_type="NONE"),
            _window(
                basis="HOURS", min_before="5", max_before="9",
                max_inclusive=True, charge_type="PERCENT", value="50",
            ),
            _window(basis="HOURS", max_before="5", charge_type="PERCENT", value="100"),
        )
        assert not _check(policy).ok

    def test_two_untimed_windows_are_an_error(self):
        policy = _policy(
            _window(basis="ANYTIME", charge_type="PERCENT", value="100"),
            _window(basis="ANYTIME", charge_type="NONE"),
        )
        assert not _check(policy).ok

    def test_mixing_timed_and_untimed_windows_is_an_error(self):
        policy = _policy(
            _window(basis="ANYTIME", charge_type="PERCENT", value="100"),
            _window(basis="HOURS", max_before="24", charge_type="NONE"),
        )
        assert not _check(policy).ok

    def test_mixing_hours_and_days_in_one_policy_is_an_error(self):
        policy = _policy(
            _window(basis="HOURS", min_before="72", charge_type="NONE"),
            _window(basis="CALENDAR_DAYS", max_before="3", charge_type="PERCENT", value="100"),
        )
        assert not _check(policy).ok

    def test_every_shipped_policy_passes_coverage(self, snapshot):
        for policy in snapshot.policies.values():
            report = _check(policy)
            assert report.ok, f"{policy.supplier_id}: {[str(e) for e in report.errors]}"


class TestRealDataFindings:
    """The warnings the shipped pack raises are the data findings list."""

    def test_no_errors_at_all(self, snapshot):
        assert snapshot.validation_report.errors == []

    def test_fx_holes_are_reported_with_their_dates(self, snapshot):
        holes = [w for w in snapshot.validation_report.warnings if w.code == "W2"]
        assert len(holes) == 4  # one per currency
        for finding in holes:
            assert finding.rows == ("2026-12-13", "2026-12-25")

    def test_the_late_payment_on_cr9001_is_reported_by_payment_id(self, snapshot):
        late = [w for w in snapshot.validation_report.warnings if w.code == "W4"]
        assert len(late) == 1
        assert "CR-9001" in late[0].message
        assert late[0].rows == ("PAY-70064",)

    def test_part_paid_bookings_are_reported(self, snapshot):
        part_paid = {
            row
            for w in snapshot.validation_report.warnings
            if w.code == "W5"
            for row in w.rows
        }
        assert part_paid == {
            "PYT-26116", "PYT-26125", "PYT-26127", "PYT-26129",
            "PYT-26131", "PYT-26135", "PYT-26138", "PYT-26143",
        }

    def test_weak_policies_are_named(self, snapshot):
        weak = {
            row for w in snapshot.validation_report.warnings if w.code == "W3" for row in w.rows
        }
        assert weak == {"SUP-109", "SUP-299"}

    def test_the_pack_has_no_pax_mismatch(self, snapshot):
        """The check exists and fires on bad data; this pack happens to be clean."""
        assert [w for w in snapshot.validation_report.warnings if w.code == "W1"] == []

    def test_component_sell_prices_tie_back_to_every_booking_total(self, snapshot):
        for booking_id, booking in snapshot.bookings.items():
            parts = sum(
                (c.sell_price_inr for c in snapshot.booking_components(booking_id)),
                Decimal("0"),
            )
            assert parts == booking.total_value_inr, booking_id
