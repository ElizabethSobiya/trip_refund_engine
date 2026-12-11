"""Run the independent recomputation inside the test suite.

tools/independent_check.py transcribes the supplier policies by hand and shares
no code with engine/. Calling it from here means the cross-check runs on every
commit rather than only when someone remembers to run the script.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from engine.quote import default_processed_at, quote_all
from tools.independent_check import recompute

CASES = ["CR-9002", "CR-9008", "CR-9017"]


@pytest.fixture(scope="module")
def engine_results(snapshot, settings):
    processed_at = default_processed_at(snapshot)
    return processed_at, {
        q.request_id: q for q in quote_all(snapshot, settings, processed_at=processed_at)
    }


@pytest.mark.parametrize("request_id", CASES)
def test_the_independent_recomputation_agrees(engine_results, request_id):
    processed_at, results = engine_results
    mine = recompute(request_id, processed_at.date())
    theirs = results[request_id]

    assert mine["cancelled_value"] == theirs.cancelled_value
    assert mine["supplier_charges"] == theirs.supplier_charges
    assert mine["pyt_fee"] == theirs.cash.pyt_fee
    assert mine["amount_paid"] == theirs.amount_paid
    assert mine["refund_cash"] == theirs.cash.refund
    assert mine["balance_due_cash"] == theirs.cash.balance_due
    assert mine["credit_note"] == theirs.credit.refund


def test_the_three_cases_cover_different_machinery(engine_results):
    """A cross-check that only exercised one code path would be weak."""
    _, results = engine_results
    assert results["CR-9002"].cash.pyt_fee == Decimal("9128")      # 1% slab
    assert results["CR-9008"].cash.pyt_fee == Decimal("5696")      # 3% slab
    assert results["CR-9017"].cash.pyt_fee == Decimal("2350")      # 5% slab, half-even
    # a 30% partial band, a per-passenger USD fee, and a retained-value case
    charges = {
        c.component_id: c.customer_charge_inr
        for c in results["CR-9002"].cancelled_components
    }
    assert charges["PYT-26106-C03"] == Decimal("32325")            # 30% of 1,07,750
    assert charges["PYT-26106-C09"] > Decimal("0")                 # Emirates USD fee
    assert results["CR-9017"].retained_value == Decimal("330110")
