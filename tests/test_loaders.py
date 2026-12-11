"""Loaders, snapshot shape and the policy registry."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from engine.loaders import build_snapshot, load_policies
from engine.models import Basis, ChargeType, Confidence, Unit
from engine.repository import CsvRepository

from tests.conftest import ROOT


class TestSnapshotShape:
    def test_the_shipped_data_pack_loads_without_a_single_error(self, snapshot):
        assert snapshot.validation_report.errors == []

    def test_everything_arrived(self, snapshot):
        assert len(snapshot.bookings) == 50
        assert len(snapshot.components) == 427
        assert len(snapshot.requests) == 21
        assert len(snapshot.policies) == 31
        assert len(snapshot.payments) == 64

    def test_money_fields_are_decimals(self, snapshot):
        booking = snapshot.bookings["PYT-26102"]
        assert isinstance(booking.total_value_inr, Decimal)
        assert booking.total_value_inr == Decimal("90600")
        component = snapshot.components["PYT-26114-C03"]
        assert component.sell_price_inr == Decimal("30370")

    def test_blank_cells_become_none_rather_than_zero(self, snapshot):
        visa = snapshot.components["PYT-26102-C08"]
        assert visa.service_time_local is None
        assert visa.nights is None
        assert visa.has_service_time is False
        hotel = snapshot.components["PYT-26102-C03"]
        assert hotel.nights == 2

    def test_requests_are_timestamped_in_ist(self, snapshot):
        request = next(r for r in snapshot.requests if r.request_id == "CR-9016")
        assert str(request.requested_at_ist.tzinfo) == "Asia/Kolkata"
        assert request.requested_at_ist.strftime("%Y-%m-%d %H:%M") == "2026-12-13 21:00"

    def test_requests_in_order_sorts_by_request_time(self, snapshot):
        ordered = snapshot.requests_in_order()
        assert [r.request_id for r in ordered[:3]] == ["CR-9001", "CR-9002", "CR-9003"]
        assert ordered[3].request_id == "CR-9004"
        assert ordered[4].request_id == "CR-9005"
        stamps = [r.requested_at_ist for r in ordered]
        assert stamps == sorted(stamps)

    def test_all_requested_components_belong_to_their_booking(self, snapshot):
        for request in snapshot.requests:
            owned = set(snapshot.components_by_booking[request.booking_id])
            for component_id in request.requested_component_ids:
                assert component_id in owned

    def test_cancel_all_is_recognised(self, snapshot):
        by_id = {r.request_id: r for r in snapshot.requests}
        assert by_id["CR-9002"].cancels_everything is True
        assert by_id["CR-9001"].cancels_everything is False
        assert by_id["CR-9001"].requested_component_ids == ("PYT-26150-C04",)


class TestRepositoryBoundary:
    def test_the_csv_repository_produces_the_same_snapshot(self):
        repo = CsvRepository("data", "config")
        snapshot = repo.load_snapshot()
        assert len(snapshot.requests) == 21
        assert repo.load_settings().charge_basis == "sell_price"


class TestPolicyRegistry:
    def test_every_supplier_used_by_a_component_has_a_policy(self, snapshot):
        used = {c.supplier_id for c in snapshot.components.values()}
        assert used <= set(snapshot.policies)

    def test_every_window_carries_its_source_clause(self, snapshot):
        for policy in snapshot.policies.values():
            for window in policy.windows:
                assert window.source_clause.strip()

    def test_every_source_clause_is_a_real_substring_of_the_supplier_text(self, snapshot):
        """Nothing in the registry may be paraphrased policy."""
        raw = (ROOT / "data" / "supplier_policies.md").read_text(encoding="utf-8")
        normalised = " ".join(raw.split())
        for policy in snapshot.policies.values():
            if policy.confidence is Confidence.MISSING:
                continue  # SUP-299's clause records the absence, by design
            for window in policy.windows:
                clause = " ".join(window.source_clause.split())
                assert clause in normalised, f"{policy.supplier_id}: {clause!r}"

    def test_the_vague_policy_is_marked_vague_and_returns_unknown_inside_the_deadline(
        self, snapshot
    ):
        policy = snapshot.policies["SUP-109"]
        assert policy.confidence is Confidence.VAGUE
        inside = [w for w in policy.windows if w.max_before == Decimal("7")]
        assert len(inside) == 1
        assert inside[0].charge_type is ChargeType.UNKNOWN

    def test_the_missing_policy_is_marked_missing(self, snapshot):
        policy = snapshot.policies["SUP-299"]
        assert policy.confidence is Confidence.MISSING
        assert all(w.charge_type is ChargeType.UNKNOWN for w in policy.windows)

    def test_emirates_fee_currency_is_usd_even_though_the_contract_is_inr(self, snapshot):
        policy = snapshot.policies["SUP-403"]
        assert policy.contract_currency == "INR"
        window = policy.windows[0]
        assert window.charge_type is ChargeType.FIXED
        assert window.currency == "USD"
        assert window.value == Decimal("150")
        assert window.unit is Unit.PASSENGER

    def test_siam_smooth_fixed_fee_is_per_transfer_not_per_passenger(self, snapshot):
        window = next(
            w for w in snapshot.policies["SUP-301"].windows
            if w.charge_type is ChargeType.FIXED
        )
        assert window.unit is Unit.COMPONENT
        assert (window.currency, window.value) == ("THB", Decimal("1500"))

    @pytest.mark.parametrize(
        "supplier_id, basis",
        [
            ("SUP-101", Basis.CALENDAR_DAYS),
            ("SUP-104", Basis.HOURS),
            ("SUP-106", Basis.ANYTIME),
            ("SUP-402", Basis.BEFORE_DEPARTURE),
            ("SUP-403", Basis.BEFORE_DEPARTURE),
            ("SUP-407", Basis.BEFORE_DEPARTURE),
        ],
    )
    def test_bases_match_the_supplier_wording(self, snapshot, supplier_id, basis):
        assert all(w.basis is basis for w in snapshot.policies[supplier_id].windows)

    def test_lufthansa_uses_strict_more_than_so_exactly_24_hours_is_charged(self, snapshot):
        """'more than 24 hours' means 24.0 itself falls on the charged side."""
        free, charged = snapshot.policies["SUP-404"].windows
        assert free.min_before == Decimal("24") and free.min_inclusive is False
        assert charged.max_before == Decimal("24") and charged.max_inclusive is True

    def test_at_least_wording_makes_exactly_x_free(self, snapshot):
        """'at least 24 hours before' means 24.0 itself is free."""
        free = snapshot.policies["SUP-201"].windows[0]
        assert free.min_before == Decimal("24") and free.min_inclusive is True


class TestRegistrySchema:
    def test_an_unknown_key_is_rejected(self, tmp_path):
        bad = tmp_path / "policies.yaml"
        bad.write_text(
            "version: t\npolicies:\n"
            "  - supplier_id: SUP-X\n    name: X\n    type: hotel\n"
            "    confidence: CLEAR\n    rate_card: nonsense\n"
            "    windows:\n      - basis: ANYTIME\n        charge_type: NONE\n"
            "        source_clause: x\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="unknown key"):
            load_policies(bad)

    def test_a_policy_with_no_windows_is_rejected(self, tmp_path):
        bad = tmp_path / "policies.yaml"
        bad.write_text(
            "policies:\n  - supplier_id: SUP-X\n    name: X\n    type: hotel\n"
            "    confidence: MISSING\n    windows: []\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="no windows"):
            load_policies(bad)

    def test_a_window_without_a_source_clause_is_rejected(self, tmp_path):
        bad = tmp_path / "policies.yaml"
        bad.write_text(
            "policies:\n  - supplier_id: SUP-X\n    name: X\n    type: hotel\n"
            "    confidence: CLEAR\n    windows:\n"
            "      - basis: ANYTIME\n        charge_type: NONE\n        source_clause: '  '\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError):
            load_policies(bad)
