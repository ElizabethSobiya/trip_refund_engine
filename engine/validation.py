"""Load-time validation.

The brief is explicit that the engine must not quietly work around bad data, so
these checks run once when the snapshot is built and anything that would make a
refund wrong is an **error** (load refuses). Anything that is merely worth an
agent's attention is a **warning** (load continues, the UI shows it).

Checks:

  E1  every supplier_id used by a component has a policy entry
  E2  policy windows do not overlap and cover the whole time axis
  E3  every currency in use has FX data
  E4  every component city has a time zone
  E5  every request points at a real booking, and every named component
      belongs to that booking
  E6  component sell prices sum to the booking total
  E7  a FIXED window's currency has FX data

  W1  travellers disagrees with the "(N pax)" in a component description
  W2  gaps in the FX feed inside its published range
  W3  policies marked VAGUE or MISSING
  W4  a payment dated after a cancellation request on the same booking
  W5  payments do not add up to the booking total (part-paid booking)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import combinations

from engine.models import Basis, ChargeType, Confidence, Snapshot

_PAX_IN_DESCRIPTION = re.compile(r"\((\d+)\s*pax\)", re.IGNORECASE)

#: Calendar-day windows are compared on the integer axis, because
#: ``days_before`` is always a whole number of days. A supplier who writes
#: "5 to 9 days" and "10 or more days" has left no real gap, even though the
#: open interval (9, 10) exists in the reals.
_INTEGER_BASES = {Basis.CALENDAR_DAYS}


@dataclass
class Finding:
    code: str
    message: str
    rows: tuple[str, ...] = ()

    def __str__(self) -> str:
        where = f" [{', '.join(self.rows)}]" if self.rows else ""
        return f"{self.code}: {self.message}{where}"


@dataclass
class ValidationReport:
    errors: list[Finding] = field(default_factory=list)
    warnings: list[Finding] = field(default_factory=list)

    def error(self, code: str, message: str, rows: tuple[str, ...] = ()) -> None:
        self.errors.append(Finding(code, message, rows))

    def warn(self, code: str, message: str, rows: tuple[str, ...] = ()) -> None:
        self.warnings.append(Finding(code, message, rows))

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> str:
        return f"{len(self.errors)} error(s), {len(self.warnings)} warning(s)"


class SnapshotInvalid(Exception):
    def __init__(self, report: ValidationReport):
        self.report = report
        detail = "\n  ".join(str(f) for f in report.errors)
        super().__init__(f"snapshot failed validation:\n  {detail}")


# --------------------------------------------------------------------------- #
# window coverage
# --------------------------------------------------------------------------- #

def _bounds(window) -> tuple[Decimal, bool, Decimal, bool]:
    """Normalise a window to a numeric interval [lo, hi] on the "before" axis."""
    lo = window.min_before if window.min_before is not None else Decimal("-1e18")
    hi = window.max_before if window.max_before is not None else Decimal("1e18")
    lo_closed = window.min_inclusive if window.min_before is not None else True
    hi_closed = window.max_inclusive if window.max_before is not None else True
    return lo, lo_closed, hi, hi_closed


def _overlaps(a, b, integer_axis: bool) -> bool:
    a_lo, a_lo_c, a_hi, a_hi_c = _bounds(a)
    b_lo, b_lo_c, b_hi, b_hi_c = _bounds(b)
    if integer_axis:
        # Shrink each interval to the integers it actually contains.
        a_lo, a_hi = _integer_span(a_lo, a_lo_c, a_hi, a_hi_c)
        b_lo, b_hi = _integer_span(b_lo, b_lo_c, b_hi, b_hi_c)
        if a_lo > a_hi or b_lo > b_hi:
            return False
        return not (a_hi < b_lo or b_hi < a_lo)
    lo = max(a_lo, b_lo)
    hi = min(a_hi, b_hi)
    if lo > hi:
        return False
    if lo == hi:
        lo_closed = (a_lo_c if a_lo == lo else True) and (b_lo_c if b_lo == lo else True)
        hi_closed = (a_hi_c if a_hi == hi else True) and (b_hi_c if b_hi == hi else True)
        return lo_closed and hi_closed
    return True


def _integer_span(lo: Decimal, lo_closed: bool, hi: Decimal, hi_closed: bool):
    first = lo.to_integral_value(rounding="ROUND_CEILING")
    if not lo_closed and first == lo:
        first += 1
    last = hi.to_integral_value(rounding="ROUND_FLOOR")
    if not hi_closed and last == hi:
        last -= 1
    return first, last


def _covers_axis(windows, integer_axis: bool) -> tuple[bool, str]:
    """Do these windows, taken together, leave no reachable value uncovered?"""
    spans = []
    for window in windows:
        lo, lo_c, hi, hi_c = _bounds(window)
        if integer_axis:
            lo, hi = _integer_span(lo, lo_c, hi, hi_c)
            if lo > hi:
                continue
            spans.append((lo, hi))
        else:
            spans.append((lo, hi))
    if not spans:
        return False, "no windows"
    spans.sort()
    cursor_lo, cursor_hi = spans[0]
    if cursor_lo > Decimal("-1e17"):
        return False, f"nothing covers values below {cursor_lo}"
    for lo, hi in spans[1:]:
        gap_allowed = Decimal("1") if integer_axis else Decimal("0")
        if lo > cursor_hi + gap_allowed:
            return False, f"gap between {cursor_hi} and {lo}"
        cursor_hi = max(cursor_hi, hi)
    if cursor_hi < Decimal("1e17"):
        return False, f"nothing covers values above {cursor_hi}"
    return True, ""


def validate_policy_windows(policy, report: ValidationReport) -> None:
    rows = (policy.supplier_id,)
    timed = [w for w in policy.windows if w.basis in (Basis.HOURS, Basis.CALENDAR_DAYS)]
    untimed = [w for w in policy.windows if w.basis not in (Basis.HOURS, Basis.CALENDAR_DAYS)]

    if untimed and timed:
        report.error(
            "E2",
            f"{policy.supplier_id} mixes timed windows with "
            f"{untimed[0].basis} windows; a policy must use one basis",
            rows,
        )
        return

    if untimed:
        if len(untimed) > 1:
            report.error(
                "E2",
                f"{policy.supplier_id} has {len(untimed)} untimed windows; "
                "an ANYTIME/BEFORE_DEPARTURE policy needs exactly one",
                rows,
            )
        return

    bases = {w.basis for w in timed}
    if len(bases) > 1:
        report.error(
            "E2",
            f"{policy.supplier_id} mixes {sorted(b.value for b in bases)} in one policy",
            rows,
        )
        return

    integer_axis = bases.pop() in _INTEGER_BASES
    for a, b in combinations(timed, 2):
        if _overlaps(a, b, integer_axis):
            report.error(
                "E2",
                f"{policy.supplier_id} windows overlap: "
                f"{a.describe_window()!r} and {b.describe_window()!r}",
                rows,
            )
    covered, why = _covers_axis(timed, integer_axis)
    if not covered:
        report.error("E2", f"{policy.supplier_id} windows do not cover the axis: {why}", rows)


# --------------------------------------------------------------------------- #
# the suite
# --------------------------------------------------------------------------- #

def validate_snapshot(snapshot: Snapshot) -> ValidationReport:
    report = ValidationReport()
    _check_policies_present(snapshot, report)
    for policy in snapshot.policies.values():
        validate_policy_windows(policy, report)
    _check_fx(snapshot, report)
    _check_timezones(snapshot, report)
    _check_requests(snapshot, report)
    _check_totals(snapshot, report)
    _check_pax(snapshot, report)
    _check_payments(snapshot, report)
    _note_weak_policies(snapshot, report)
    return report


def _check_policies_present(snapshot: Snapshot, report: ValidationReport) -> None:
    used = {c.supplier_id for c in snapshot.components.values()}
    for supplier_id in sorted(used - set(snapshot.policies)):
        offenders = tuple(
            c.component_id for c in snapshot.components.values() if c.supplier_id == supplier_id
        )[:5]
        report.error(
            "E1",
            f"no policy entry for {supplier_id}; add one (use confidence MISSING "
            "with an UNKNOWN window if the supplier never sent terms)",
            offenders,
        )
    for supplier_id in sorted(set(snapshot.policies) - used):
        report.warn("W0", f"policy {supplier_id} is configured but unused by any component")


def _check_fx(snapshot: Snapshot, report: ValidationReport) -> None:
    needed = {c.supplier_currency.upper() for c in snapshot.components.values()}
    for window_ccy in (
        w.currency.upper()
        for p in snapshot.policies.values()
        for w in p.windows
        if w.charge_type is ChargeType.FIXED and w.currency
    ):
        needed.add(window_ccy)
    available = set(snapshot.fx.currencies) | {"INR"}
    for currency in sorted(needed - available):
        report.error("E3", f"no FX data for {currency}, which is used by the data pack")

    for currency, holes in sorted(snapshot.fx.missing_dates().items()):
        report.warn(
            "W2",
            f"FX feed for {currency} has {len(holes)} missing date(s); "
            "requests on those dates fall back to the most recent earlier rate",
            tuple(str(d) for d in holes),
        )


def _check_timezones(snapshot: Snapshot, report: ValidationReport) -> None:
    for city in sorted({c.city for c in snapshot.components.values()}):
        if city not in snapshot.timezones:
            report.error("E4", f"no time zone configured for city {city!r}")


def _check_requests(snapshot: Snapshot, report: ValidationReport) -> None:
    for request in snapshot.requests:
        rows = (request.request_id,)
        if request.booking_id not in snapshot.bookings:
            report.error("E5", f"{request.request_id} names unknown booking {request.booking_id}", rows)
            continue
        owned = set(snapshot.components_by_booking.get(request.booking_id, ()))
        for component_id in request.requested_component_ids:
            if component_id not in snapshot.components:
                report.error("E5", f"{request.request_id} names unknown component {component_id}", rows)
            elif component_id not in owned:
                report.error(
                    "E5",
                    f"{request.request_id} names {component_id}, which belongs to "
                    f"{snapshot.components[component_id].booking_id}, not {request.booking_id}",
                    rows,
                )


def _check_totals(snapshot: Snapshot, report: ValidationReport) -> None:
    for booking_id, booking in snapshot.bookings.items():
        parts = sum(
            (c.sell_price_inr for c in snapshot.booking_components(booking_id)), Decimal("0")
        )
        if parts != booking.total_value_inr:
            report.error(
                "E6",
                f"{booking_id} components sum to {parts} but total_value_inr is "
                f"{booking.total_value_inr}",
                (booking_id,),
            )


def _check_pax(snapshot: Snapshot, report: ValidationReport) -> None:
    for component in snapshot.components.values():
        match = _PAX_IN_DESCRIPTION.search(component.description)
        if not match:
            continue
        booking = snapshot.bookings.get(component.booking_id)
        if booking and int(match.group(1)) != booking.travellers:
            report.warn(
                "W1",
                f"{component.component_id} description says {match.group(1)} pax but "
                f"{component.booking_id} records {booking.travellers} travellers",
                (component.component_id,),
            )


def _check_payments(snapshot: Snapshot, report: ValidationReport) -> None:
    for request in snapshot.requests:
        late = [
            p
            for p in snapshot.payments_for(request.booking_id)
            if p.payment_date > request.requested_at_ist.date()
        ]
        if late:
            report.warn(
                "W4",
                f"{request.request_id} has {len(late)} payment(s) dated after the request",
                tuple(p.payment_id for p in late),
            )
    for booking_id, booking in snapshot.bookings.items():
        paid = sum((p.amount_inr for p in snapshot.payments_for(booking_id)), Decimal("0"))
        if paid != booking.total_value_inr:
            report.warn(
                "W5",
                f"{booking_id} has paid {paid} of {booking.total_value_inr}; "
                "part-paid booking, expect a balance due on cancellation",
                (booking_id,),
            )


def _note_weak_policies(snapshot: Snapshot, report: ValidationReport) -> None:
    for policy in snapshot.policies.values():
        if policy.confidence is Confidence.MISSING:
            report.warn(
                "W3",
                f"{policy.supplier_id} ({policy.name}) has no policy on file; "
                "charges for it return None",
                (policy.supplier_id,),
            )
        elif policy.confidence is Confidence.VAGUE:
            report.warn(
                "W3",
                f"{policy.supplier_id} ({policy.name}) policy names a deadline but no "
                "amount; charges inside the deadline return None",
                (policy.supplier_id,),
            )
