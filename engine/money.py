"""Money helpers.

Every rupee figure in this system is a ``Decimal`` built from a string. Floats
are never used in a money path: 0.1 + 0.2 is not 0.3 in binary floating point,
and a refund that is a paisa out is a refund an agent cannot explain.

Rounding happens at three places only, and nowhere else:

  1. each component's charge, once converted to INR
  2. the Pickyourtrail cancellation fee
  3. the final settlement figures

Intermediate arithmetic stays at full Decimal precision.

The rounding mode is ROUND_HALF_EVEN ("banker's rounding"), which the worked
examples confirm twice over:

  * example 5: a fee of 1,992.50 was recorded as 1,992 (down, to even)
  * example 4: a fee of   693.50 was recorded as   694 (up, to even)

Half-up would have given 1,993 in the first case; half-down would have given
693 in the second. Only half-even produces both.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN, getcontext
from typing import Iterable

# Generous working precision: all inputs are small, so this only guards against
# surprises when percentages and FX rates are chained together.
getcontext().prec = 28

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")

#: The quantum we settle in. All customer-facing money is whole rupees.
RUPEE = Decimal("1")


def dec(value: str | int | Decimal | None) -> Decimal | None:
    """Build a Decimal from a string/int/Decimal, never from a float.

    ``None`` passes through, because an unknown charge is ``None`` and must stay
    distinguishable from a zero charge.
    """
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):  # pragma: no cover - guarded deliberately
        raise TypeError(
            "refusing to build money from a float; pass the digits as a string"
        )
    text = str(value).strip().replace(",", "")
    if text == "":
        return None
    return Decimal(text)


def require(value: str | int | Decimal, field: str = "value") -> Decimal:
    """Like :func:`dec` but rejects a missing value outright."""
    out = dec(value)
    if out is None:
        raise ValueError(f"{field} is required and must not be blank")
    return out


def to_rupees(amount: Decimal) -> Decimal:
    """Round a Decimal to whole rupees with ROUND_HALF_EVEN."""
    return amount.quantize(RUPEE, rounding=ROUND_HALF_EVEN)


def percent_of(percentage: Decimal, base: Decimal) -> Decimal:
    """``percentage`` per cent of ``base``, unrounded."""
    return (percentage / HUNDRED) * base


def total(amounts: Iterable[Decimal | None]) -> Decimal | None:
    """Sum amounts, returning ``None`` if any single amount is unknown.

    This is the rule that keeps "we cannot determine this" from silently
    decaying into "the supplier charges nothing".
    """
    running = ZERO
    for amount in amounts:
        if amount is None:
            return None
        running += amount
    return running


def total_known(amounts: Iterable[Decimal | None]) -> Decimal:
    """Sum only the amounts we do know. Used to build charge ranges."""
    return sum((a for a in amounts if a is not None), ZERO)


def fmt_inr(amount: Decimal | None, blank: str = "not determined") -> str:
    """Format rupees the Indian way: 1,05,150 rather than 105,150."""
    if amount is None:
        return blank
    negative = amount < 0
    digits = str(abs(to_rupees(amount)))
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        digits = ",".join(groups + [tail])
    return ("-" if negative else "") + "Rs " + digits


def fmt_amount(amount: Decimal | None, currency: str, blank: str = "-") -> str:
    """Format a supplier-currency amount, trimming pointless trailing zeros."""
    if amount is None:
        return blank
    if currency == "INR":
        return fmt_inr(amount)
    if amount == amount.to_integral_value():
        return f"{currency} {int(amount):,}"
    return f"{currency} {format(amount.normalize(), ',f')}"
