"""FX lookup and the fallback rule."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from engine.fx import FxLookupError, FxTable
from engine.models import FxRate


@pytest.fixture
def table():
    return FxTable(
        [
            FxRate(date="2026-12-11", currency="THB", inr_per_unit="2.6300"),
            FxRate(date="2026-12-12", currency="THB", inr_per_unit="2.6400"),
            # 13 Dec deliberately absent, as in the real feed
            FxRate(date="2026-12-14", currency="THB", inr_per_unit="2.6500"),
            FxRate(date="2026-12-12", currency="USD", inr_per_unit="89.0000"),
        ]
    )


def test_exact_date_is_used_when_published(table):
    quote = table.quote("THB", date(2026, 12, 12))
    assert quote.rate == Decimal("2.6400")
    assert quote.rate_date == date(2026, 12, 12)
    assert quote.fallback is False


def test_missing_date_falls_back_to_the_most_recent_earlier_rate(table):
    quote = table.quote("THB", date(2026, 12, 13))
    assert quote.rate == Decimal("2.6400")
    assert quote.rate_date == date(2026, 12, 12)
    assert quote.fallback is True


def test_fallback_never_reaches_forward_in_time(table):
    """A rate published tomorrow was not knowable when the customer asked."""
    quote = table.quote("THB", date(2026, 12, 13))
    assert quote.rate_date < date(2026, 12, 13)
    assert quote.rate != Decimal("2.6500")


def test_inr_needs_no_conversion_and_never_falls_back(table):
    quote = table.quote("INR", date(2026, 12, 13))
    assert quote.rate == Decimal("1")
    assert quote.fallback is False
    assert quote.rate_date is None


def test_a_currency_with_no_history_at_all_is_an_error(table):
    with pytest.raises(FxLookupError):
        table.quote("JPY", date(2026, 12, 12))


def test_a_date_before_the_feed_starts_is_an_error(table):
    with pytest.raises(FxLookupError):
        table.quote("THB", date(2026, 1, 1))


def test_missing_dates_are_reported_for_validation(table):
    assert table.missing_dates()["THB"] == [date(2026, 12, 13)]


class TestRealFeed:
    """The shipped feed has exactly two holes, and they matter."""

    def test_13_and_25_december_are_missing_for_every_currency(self, snapshot):
        gaps = snapshot.fx.missing_dates()
        assert set(gaps) == {"EUR", "SGD", "THB", "USD"}
        for currency, holes in gaps.items():
            assert holes == [date(2026, 12, 13), date(2026, 12, 25)], currency

    def test_cr9016_request_date_falls_in_a_hole(self, snapshot):
        """CR-9016 is dated 13 Dec, so every conversion it needs falls back."""
        request = next(r for r in snapshot.requests if r.request_id == "CR-9016")
        assert request.requested_at_ist.date() == date(2026, 12, 13)
        quote = snapshot.fx.quote("THB", request.requested_at_ist.date())
        assert quote.fallback is True
        assert quote.rate_date == date(2026, 12, 12)

    def test_every_currency_the_data_uses_has_rates(self, snapshot):
        used = {c.supplier_currency for c in snapshot.components.values()}
        for currency in used:
            if currency == "INR":
                continue
            assert currency in snapshot.fx.currencies
