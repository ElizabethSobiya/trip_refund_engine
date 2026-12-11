"""Fee slabs and the settlement ledger.

Two separate pieces of arithmetic live here.

**The Pickyourtrail fee** is charged on the value of the services being
cancelled, including the non-refundable ones. Worked example 1 is the proof:
the customer's whole 90,600 trip was cancelled, 65,310 of it was
non-refundable, and the 5% fee was still 4,530 - five per cent of the full
90,600, not of the 25,290 that was actually refundable.

**The settlement** is a ledger, and the order of subtraction is what makes it
explainable. Money the customer has given us pays for what they are keeping
first, then for supplier charges, then for our fee. Whatever survives is the
refund; if nothing survives, the remainder is a balance due:

    held        = payments counted - refunds already issued
    retained    = booking total - sell price of everything cancelled so far
    charges_all = earlier supplier charges + earlier fees + this request's charges
    net_cash    = held - retained - charges_all - this request's fee
    net_credit  = held - retained - charges_all          (fee waived)

    refund      = max(0, net)        balance_due = max(0, -net)

Doing it this way means a part-paid booking shows a balance due rather than a
fictitious refund, and a second cancellation on the same booking cannot refund
money that the first one already paid out.
"""

from __future__ import annotations

from decimal import Decimal

from engine.models import PriorState, Settings, Settlement
from engine.money import ZERO, percent_of, to_rupees

#: The fee slabs, as published in pyt_cancellation_policy.md.
#:   (upper bound inclusive, rate per cent). None means "no upper bound".
FEE_SLABS: tuple[tuple[Decimal | None, Decimal], ...] = (
    (Decimal("100000"), Decimal("5")),
    (Decimal("200000"), Decimal("3")),
    (None, Decimal("1")),
)


def fee_rate_for(value: Decimal) -> Decimal:
    """The single rate that applies to a cancelled value.

    The published table reads "Up to Rs 1,00,000 -> 5%" and "Rs 1,00,000 to
    Rs 2,00,000 -> 3%", so the two bands both appear to claim exactly one lakh.
    We take "up to" as inclusive, which puts exactly 1,00,000 in the 5% band
    and exactly 2,00,000 in the 3% band.

    Note that this creates a cliff rather than a taper: a cancelled value of
    1,00,000 attracts a 5,000 fee while 1,00,001 attracts 3,000. The slab table
    as published does that, so `flat` reproduces it; `banded` smooths it.
    """
    for upper, rate in FEE_SLABS:
        if upper is None or value <= upper:
            return rate
    return FEE_SLABS[-1][1]  # pragma: no cover - unreachable, last bound is None


def pyt_fee(value: Decimal, settings: Settings) -> Decimal:
    """The fee on a cancelled value, rounded to whole rupees.

    ``flat`` puts one rate on the whole value and is the mode every worked
    example uses. ``banded`` charges each slab only on the slice of value
    inside it, which is the kinder reading of the same table and removes the
    cliff at one lakh; it is off by default because it does not reproduce the
    hand calculations.
    """
    if value <= ZERO:
        return ZERO

    if settings.fee_slab_mode == "banded":
        total = ZERO
        floor = ZERO
        for upper, rate in FEE_SLABS:
            ceiling = value if upper is None else min(value, upper)
            if ceiling > floor:
                total += percent_of(rate, ceiling - floor)
            floor = ceiling
            if upper is not None and value <= upper:
                break
        return to_rupees(total)

    return to_rupees(percent_of(fee_rate_for(value), value))


def cap_fee(
    fee: Decimal, cancelled_value: Decimal, supplier_charges: Decimal, settings: Settings
) -> tuple[Decimal, bool]:
    """Hold the fee down so our own charge cannot put the customer in debt.

    Worked example 4 shows a refund of -694: the supplier kept the whole ticket
    price and our 5% fee then pushed the customer into owing us money for the
    privilege of being charged. Supplier charges are the supplier's to keep,
    but our fee is ours to set, so we cap it at whatever is actually left.

    This is a deliberate deviation from the hand calculation. Turn
    ``cap_fee_at_refundable`` off in settings.yaml to reproduce the -694.
    """
    if not settings.cap_fee_at_refundable:
        return fee, False
    headroom = cancelled_value - supplier_charges
    if headroom < ZERO:
        headroom = ZERO
    if fee > headroom:
        return headroom, True
    return fee, False


def settle(
    *,
    amount_paid: Decimal,
    booking_total: Decimal,
    cancelled_value_all: Decimal,
    charges_all: Decimal,
    fee_this_request: Decimal,
    prior: PriorState,
) -> tuple[Settlement, Settlement, dict[str, Decimal]]:
    """Run the ledger for both options.

    ``cancelled_value_all`` is the sell price of everything cancelled on this
    booking so far, earlier requests included - that is what makes ``retained``
    correct on a second cancellation.

    Returns (cash, credit, workings) where ``workings`` carries the
    intermediate figures for the trace.
    """
    held = amount_paid - prior.refunds_issued
    retained = booking_total - cancelled_value_all
    net_credit = held - retained - charges_all
    net_cash = net_credit - fee_this_request

    workings = {
        "held": held,
        "retained": retained,
        "charges_all": charges_all,
        "net_cash": net_cash,
        "net_credit": net_credit,
    }

    cash = Settlement(
        refund=to_rupees(max(ZERO, net_cash)),
        balance_due=to_rupees(max(ZERO, -net_cash)),
        pyt_fee=to_rupees(fee_this_request),
    )
    credit = Settlement(
        refund=to_rupees(max(ZERO, net_credit)),
        balance_due=to_rupees(max(ZERO, -net_credit)),
        pyt_fee=ZERO,
    )
    return cash, credit, workings
