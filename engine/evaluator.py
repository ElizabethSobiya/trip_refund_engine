"""Per-component evaluation: which policy window applies, and what it costs.

One component in, one :class:`ComponentQuote` out. No aggregation, no fees, no
ledger - those live in settlement.py. Everything here is pure.

The order of work for a cancellable component is:

  1. place it on the clock (local -> UTC, hours_before, days_before)
  2. find the one window whose band contains that measurement
  3. turn the window into a raw charge, in whatever currency it names
  4. convert to INR at the request-date rate, then round
  5. cap at the sell price, because a supplier cannot charge the customer more
     than the customer paid us for that item

An unknown charge stops at step 3 and stays ``None`` all the way out.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Sequence

from engine.fx import FxTable
from engine.models import (
    Basis,
    Booking,
    ChargeType,
    Component,
    ComponentQuote,
    Confidence,
    Flag,
    PolicyWindow,
    Settings,
    SupplierPolicy,
    Unit,
)
from engine.money import ZERO, fmt_amount, fmt_inr, percent_of, to_rupees
from engine.timeutil import (
    TimezoneRegistry,
    days_before as calc_days_before,
    hours_before as calc_hours_before,
    hours_since_local_midnight,
    hours_to_next_local_midnight,
    local_service_datetime,
    parse_time,
    to_utc,
)

#: Component types that have no service time of their own and are consumed by
#: the trip as a whole rather than on a particular day.
PAPERWORK_TYPES = frozenset({"visa", "insurance"})


# --------------------------------------------------------------------------- #
# window selection
# --------------------------------------------------------------------------- #

def window_matches(window: PolicyWindow, hours: Decimal, days: int) -> bool:
    """Does ``window`` cover this measurement?

    ANYTIME and BEFORE_DEPARTURE always match - a component only reaches here
    if it has not been used yet, which is the only condition those bases carry.

    For the timed bases the measurement is compared against the window's band
    on the "amount of time before the service" axis. ``min_inclusive`` carries
    the boundary wording: "at least X" / "X or more" / "up to X" make exactly X
    free, while "more than X" puts exactly X on the charged side.
    """
    if window.basis in (Basis.ANYTIME, Basis.BEFORE_DEPARTURE):
        return True

    measured = hours if window.basis is Basis.HOURS else Decimal(days)

    if window.min_before is not None:
        if window.min_inclusive:
            if measured < window.min_before:
                return False
        elif measured <= window.min_before:
            return False

    if window.max_before is not None:
        if window.max_inclusive:
            if measured > window.max_before:
                return False
        elif measured >= window.max_before:
            return False

    return True


def select_window(
    policy: SupplierPolicy, hours: Decimal, days: int
) -> PolicyWindow | None:
    for window in policy.windows:
        if window_matches(window, hours, days):
            return window
    return None


def near_boundary(
    policy: SupplierPolicy,
    hours: Decimal,
    days: int,
    request_utc,
    service_zone,
    tolerance: Decimal,
) -> bool:
    """Is the request close enough to a window edge to be worth a second look?

    Hours-based policies compare directly against each finite edge. Day-based
    policies cannot: the thing that moves is the *date*, and it moves at local
    midnight. So the test there is whether local midnight is within tolerance
    and whether crossing it would change the answer.
    """
    timed = [w for w in policy.windows if w.basis in (Basis.HOURS, Basis.CALENDAR_DAYS)]
    if not timed:
        return False

    if timed[0].basis is Basis.HOURS:
        for window in timed:
            for edge in (window.min_before, window.max_before):
                if edge is not None and abs(hours - edge) <= tolerance:
                    return True
        return False

    current = select_window(policy, hours, days)
    if current is None:
        return False
    if hours_to_next_local_midnight(request_utc, service_zone) <= tolerance:
        later = select_window(policy, hours, days - 1)
        if later is not None and later.source_clause != current.source_clause:
            return True
    if hours_since_local_midnight(request_utc, service_zone) <= tolerance:
        earlier = select_window(policy, hours, days + 1)
        if earlier is not None and earlier.source_clause != current.source_clause:
            return True
    return False


# --------------------------------------------------------------------------- #
# charge arithmetic
# --------------------------------------------------------------------------- #

def charge_base(component: Component, settings: Settings) -> Decimal:
    """What a percentage is taken on.

    Default is the sell price, which is what the worked examples use: Patong's
    50% came to 15,185, exactly half of the 30,370 sell price, and nothing to
    do with the 10,400 THB supplier cost.
    """
    if settings.charge_basis == "supplier_cost":
        return component.supplier_cost
    return component.sell_price_inr


def fixed_units(window: PolicyWindow, booking: Booking) -> Decimal:
    """How many times a fixed fee applies: per passenger, or once per item."""
    if window.unit is Unit.PASSENGER:
        return Decimal(booking.travellers)
    return Decimal("1")


# --------------------------------------------------------------------------- #
# the evaluation
# --------------------------------------------------------------------------- #

def is_already_used(
    component: Component,
    booking: Booking,
    request_utc,
    request_date_ist: date,
    service_utc,
    settings: Settings,
) -> bool:
    """Has this component already been consumed?

    The general test is whether the service instant has passed. Visa and
    insurance need their own rule: they have no service time, so the general
    test would call them used from midnight on the departure date, which is
    wrong - a visa cancelled on the morning of departure is still a visa the
    customer paid for and can still be charged for. They count as used once the
    departure date itself has passed.
    """
    if component.type in PAPERWORK_TYPES and settings.visa_insurance_used_after_departure:
        return request_date_ist > booking.departure_date
    return service_utc <= request_utc


def visa_submission_doubtful(reason: str, settings: Settings) -> bool:
    """Does the stated reason suggest the visa was never actually submitted?"""
    lowered = (reason or "").lower()
    return any(phrase in lowered for phrase in settings.visa_not_submitted_phrases)


def evaluate_component(
    component: Component,
    booking: Booking,
    policy: SupplierPolicy,
    request_utc,
    request_date_ist: date,
    fx: FxTable,
    timezones: TimezoneRegistry,
    settings: Settings,
    reason: str = "",
    requested: bool = True,
    already_cancelled: bool = False,
) -> ComponentQuote:
    """Evaluate one component against its supplier policy."""
    zone_name = timezones.zone_name(component.city)
    zone = timezones.zone(component.city)
    service_local = local_service_datetime(
        component.service_date, parse_time(component.service_time_local), zone
    )
    service_utc = to_utc(service_local)
    hours = calc_hours_before(service_utc, request_utc)
    days = calc_days_before(component.service_date, request_utc, zone)

    flags: list[Flag] = []
    used = is_already_used(
        component, booking, request_utc, request_date_ist, service_utc, settings
    )

    common = dict(
        component_id=component.component_id,
        type=component.type,
        description=component.description,
        supplier_id=component.supplier_id,
        supplier_name=component.supplier_name,
        city=component.city,
        timezone=zone_name,
        service_local=service_local,
        service_utc=service_utc,
        hours_before=hours,
        days_before=days,
        sell_price_inr=component.sell_price_inr,
        supplier_cost=component.supplier_cost,
        supplier_currency=component.supplier_currency,
        policy_confidence=policy.confidence,
        already_used=used,
    )

    # -- not part of the cancelled set ------------------------------------- #

    if already_cancelled:
        return ComponentQuote(
            **common,
            cancelled=False,
            explanation=(
                f"Already cancelled by an earlier request on this booking; "
                f"not charged again."
            ),
            flags=(Flag.OVERLAPPING_REQUEST,),
        )

    if not requested:
        return ComponentQuote(
            **common,
            cancelled=False,
            explanation="Kept - the customer did not ask to cancel this.",
        )

    if used:
        when = (
            f"the trip departed on {booking.departure_date:%d %b %Y}"
            if component.type in PAPERWORK_TYPES
            else f"it was due on {service_local:%d %b %Y at %H:%M} local time"
        )
        return ComponentQuote(
            **common,
            cancelled=False,
            explanation=(
                f"Cannot be cancelled - {when}, which is already past. "
                "It stays on the booking and is not refundable."
            ),
            flags=(Flag.PARTIALLY_USED,),
        )

    # -- the visa override ------------------------------------------------- #

    if component.type == "visa" and visa_submission_doubtful(reason, settings):
        return ComponentQuote(
            **common,
            cancelled=True,
            window_basis=policy.windows[0].basis,
            window_description=policy.windows[0].describe_window(),
            window_charge_description=policy.windows[0].describe_charge(),
            source_clause=policy.windows[0].source_clause,
            raw_charge_currency=component.supplier_currency,
            explanation=(
                "The reason given suggests the visa application may never have been "
                "submitted. VisaEase only charge once an application is in, so the "
                "charge cannot be determined until someone confirms the status."
            ),
            flags=(Flag.VISA_STATUS_UNKNOWN,),
        )

    # -- place it in a window ---------------------------------------------- #

    window = select_window(policy, hours, days)
    if window is None:
        return ComponentQuote(
            **common,
            cancelled=True,
            explanation=(
                f"No window in {policy.supplier_id}'s policy covers a cancellation "
                f"{_timing_phrase(policy, hours, days)}. Charge cannot be determined."
            ),
            flags=(Flag.MISSING_POLICY,),
        )

    if near_boundary(
        policy, hours, days, request_utc, zone, settings.near_boundary_hours
    ):
        flags.append(Flag.NEAR_BOUNDARY)
    if policy.assumed_issued:
        flags.append(Flag.ASSUMED_ISSUED)

    window_info = dict(
        window_basis=window.basis,
        window_description=window.describe_window(),
        window_charge_description=window.describe_charge(),
        source_clause=window.source_clause,
    )

    # -- unknown charge ----------------------------------------------------- #

    if window.charge_type is ChargeType.UNKNOWN:
        flags.append(
            Flag.MISSING_POLICY
            if policy.confidence is Confidence.MISSING
            else Flag.AMBIGUOUS_POLICY
        )
        if policy.confidence is Confidence.MISSING:
            explanation = (
                f"{policy.name} never sent us a cancellation policy, so their charge "
                f"cannot be determined. It is somewhere between nothing and the full "
                f"{fmt_inr(component.sell_price_inr)}."
            )
        else:
            explanation = (
                f"{policy.name}'s policy says \"{window.source_clause}\" but never "
                f"states an amount. The cancellation is "
                f"{_timing_phrase(policy, hours, days)}, so a charge does apply, but "
                f"it cannot be determined - anything from nothing to the full "
                f"{fmt_inr(component.sell_price_inr)}."
            )
        return ComponentQuote(
            **common, **window_info, cancelled=True,
            raw_charge_currency=component.supplier_currency,
            explanation=explanation,
            flags=tuple(flags),
        )

    # -- no charge ---------------------------------------------------------- #

    if window.charge_type is ChargeType.NONE:
        return ComponentQuote(
            **common, **window_info, cancelled=True,
            raw_charge_supplier_ccy=ZERO,
            raw_charge_currency=component.supplier_currency,
            raw_charge_inr=ZERO,
            customer_charge_inr=ZERO,
            explanation=(
                f"Free to cancel - {_timing_phrase(policy, hours, days)}, and "
                f"{policy.name} charge nothing {window.describe_window()}."
            ),
            flags=tuple(flags),
        )

    # -- percentage --------------------------------------------------------- #

    if window.charge_type is ChargeType.PERCENT:
        base = charge_base(component, settings)
        raw_inr = to_rupees(percent_of(window.value, base))
        customer, capped = _cap(raw_inr, component, settings)
        if capped:
            flags.append(Flag.CHARGE_CAPPED)
        pct = window.describe_charge()
        if window.value == Decimal("100"):
            lead = f"{policy.name} charge the full amount"
        else:
            lead = f"{policy.name} charge {pct}"
        return ComponentQuote(
            **common, **window_info, cancelled=True,
            raw_charge_supplier_ccy=None,
            raw_charge_currency="INR",
            raw_charge_inr=raw_inr,
            customer_charge_inr=customer,
            fx_rate=None,
            fx_date_used=None,
            explanation=(
                f"{lead} {window.describe_window()}, and this cancellation is "
                f"{_timing_phrase(policy, hours, days)}. "
                f"{_pct_arithmetic(window.value, base, raw_inr)}"
            ),
            flags=tuple(flags),
        )

    # -- fixed fee ---------------------------------------------------------- #

    units = fixed_units(window, booking)
    raw_ccy = window.value * units
    currency = (window.currency or "INR").upper()
    fx_quote = fx.quote(currency, request_date_ist)
    if fx_quote.fallback:
        flags.append(Flag.FX_FALLBACK)
    raw_inr = to_rupees(raw_ccy * fx_quote.rate)
    customer, capped = _cap(raw_inr, component, settings)
    if capped:
        flags.append(Flag.CHARGE_CAPPED)

    per = "per passenger" if window.unit is Unit.PASSENGER else "per transfer"
    sums = f"{fmt_amount(window.value, currency)} {per}"
    if units != Decimal("1"):
        sums += f" x {int(units)} = {fmt_amount(raw_ccy, currency)}"
    if currency != "INR":
        sums += (
            f", converted at {fx_quote.rate} INR per {currency}"
            f" ({fx_quote.rate_date:%d %b %Y})"
            f" = {fmt_inr(raw_inr)}"
        )
    elif units == Decimal("1"):
        # With more than one unit the multiplication above already showed the total.
        sums += f" = {fmt_inr(raw_inr)}"

    return ComponentQuote(
        **common, **window_info, cancelled=True,
        raw_charge_supplier_ccy=raw_ccy,
        raw_charge_currency=currency,
        raw_charge_inr=raw_inr,
        customer_charge_inr=customer,
        fx_rate=fx_quote.rate,
        fx_date_used=fx_quote.rate_date,
        explanation=(
            f"{policy.name} charge a flat fee {window.describe_window()}, and this "
            f"cancellation is {_timing_phrase(policy, hours, days)}. {sums}."
        ),
        flags=tuple(flags),
    )


def _cap(raw_inr: Decimal, component: Component, settings: Settings) -> tuple[Decimal, bool]:
    """A supplier charge can never exceed what the customer paid for the item."""
    if settings.cap_charge_at_sell_price and raw_inr > component.sell_price_inr:
        return component.sell_price_inr, True
    return raw_inr, False


def _timing_phrase(policy: SupplierPolicy, hours: Decimal, days: int) -> str:
    """How far ahead the request is, phrased in the supplier's own unit.

    A policy that measures in hours gets hours, because that is the number the
    deadline turns on. A policy with no deadline at all gets whichever unit
    reads naturally - "36 days before" rather than "879.5 hours before".
    """
    timed = [w for w in policy.windows if w.basis in (Basis.HOURS, Basis.CALENDAR_DAYS)]
    if timed and timed[0].basis is Basis.HOURS:
        return _hours_phrase(hours)
    if not timed and abs(hours) < Decimal("48"):
        return _hours_phrase(hours)
    if days == 0:
        return "on the day itself"
    if days == 1:
        return "1 day before"
    if days < 0:
        return f"{abs(days)} days after it was due"
    return f"{days} days before"


def _hours_phrase(hours: Decimal) -> str:
    whole = hours.quantize(Decimal("0.1"))
    if whole == whole.to_integral_value():
        whole = whole.to_integral_value()
    if whole == Decimal("1"):
        return "1 hour before"
    return f"{whole} hours before"


def _pct_arithmetic(pct: Decimal, base: Decimal, result: Decimal) -> str:
    if pct == Decimal("100"):
        return f"That is the whole {fmt_inr(base)}."
    shown = pct.to_integral_value() if pct == pct.to_integral_value() else pct
    return f"That is {shown}% of {fmt_inr(base)} = {fmt_inr(result)}."
