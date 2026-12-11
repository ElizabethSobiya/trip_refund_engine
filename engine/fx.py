"""FX lookup with an explicit fallback rule.

The rate used is the one published on the request date, read in IST. The feed
has holes - 13 and 25 December 2026 are both missing - so when the request date
has no rate we walk backwards to the most recent earlier date and say so by
raising FX_FALLBACK. Walking *backwards* matters: a later rate was not knowable
at the moment the customer asked, and a refund has to be reproducible from what
was on the desk at the time.

INR needs no conversion and never produces a fallback.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from engine.models import FxRate


class FxLookupError(LookupError):
    pass


class FxQuote:
    """The outcome of one lookup: the rate, its date, and whether we fell back."""

    __slots__ = ("currency", "rate", "rate_date", "fallback")

    def __init__(self, currency: str, rate: Decimal, rate_date: date | None, fallback: bool):
        self.currency = currency
        self.rate = rate
        self.rate_date = rate_date
        self.fallback = fallback

    def __repr__(self) -> str:  # pragma: no cover
        return f"FxQuote({self.currency} {self.rate} @ {self.rate_date} fallback={self.fallback})"


class FxTable:
    """Immutable date+currency -> rate table."""

    def __init__(self, rates: list[FxRate]):
        self._by_currency: dict[str, dict[date, Decimal]] = {}
        for row in rates:
            self._by_currency.setdefault(row.currency, {})[row.date] = row.inr_per_unit
        self._sorted_dates: dict[str, list[date]] = {
            ccy: sorted(table) for ccy, table in self._by_currency.items()
        }

    # -- introspection, used by validation and the UI ---------------------- #

    @property
    def currencies(self) -> list[str]:
        return sorted(self._by_currency)

    def dates_for(self, currency: str) -> list[date]:
        return list(self._sorted_dates.get(currency, ()))

    def missing_dates(self) -> dict[str, list[date]]:
        """Gaps inside each currency's own published range."""
        gaps: dict[str, list[date]] = {}
        for ccy, dates in self._sorted_dates.items():
            if not dates:
                continue
            holes = []
            cursor = dates[0]
            available = set(dates)
            while cursor <= dates[-1]:
                if cursor not in available:
                    holes.append(cursor)
                cursor = date.fromordinal(cursor.toordinal() + 1)
            if holes:
                gaps[ccy] = holes
        return gaps

    # -- the lookup -------------------------------------------------------- #

    def quote(self, currency: str, on: date) -> FxQuote:
        currency = currency.upper()
        if currency == "INR":
            return FxQuote("INR", Decimal("1"), None, False)

        table = self._by_currency.get(currency)
        if not table:
            raise FxLookupError(f"no FX data at all for {currency}")

        exact = table.get(on)
        if exact is not None:
            return FxQuote(currency, exact, on, False)

        earlier = [d for d in self._sorted_dates[currency] if d < on]
        if not earlier:
            raise FxLookupError(
                f"no FX rate for {currency} on {on} and none published earlier"
            )
        fallback_date = earlier[-1]
        return FxQuote(currency, table[fallback_date], fallback_date, True)
