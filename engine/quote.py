"""The engine entry point: ``quote(request, snapshot, settings, prior_state)``.

Pure by construction. No file reads, no global state, no ``datetime.now()``.
The processing instant is handed in, which is what makes a quote reproducible:
run it again next March with the same inputs and you get the same number and
the same trace.

Pipeline:

    validate -> evaluate components -> aggregate -> PYT fee -> settle
             -> status + flags + trace

``prior_state`` carries what earlier requests on the same booking already did.
Processing requests in ``requested_at_ist`` order and folding each result into
the state is what makes duplicates and overlaps detectable, and what stops a
second cancellation refunding money the first one already paid out.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from engine.evaluator import PAPERWORK_TYPES, evaluate_component
from engine.models import (
    CancellationRequest,
    ChargeRange,
    ComponentQuote,
    Flag,
    PriorState,
    Quote,
    Settings,
    Settlement,
    Snapshot,
    Status,
    TraceStep,
)
from engine.money import ZERO, fmt_inr, to_rupees, total, total_known
from engine.settlement import cap_fee, fee_rate_for, pyt_fee, settle
from engine.timeutil import add_months, to_utc

_PAX_IN_DESCRIPTION = re.compile(r"\((\d+)\s*pax\)", re.IGNORECASE)

#: Flags that mean a human has to look at this before anyone quotes a number.
REVIEW_FLAGS = frozenset(
    {
        Flag.MISSING_POLICY,
        Flag.AMBIGUOUS_POLICY,
        Flag.VISA_STATUS_UNKNOWN,
        Flag.PAX_MISMATCH,
    }
)

INSURANCE_SUPPLIER_TYPES = frozenset({"insurance"})


def quote(
    request: CancellationRequest,
    snapshot: Snapshot,
    settings: Settings,
    prior_state: PriorState | None = None,
    processed_at: datetime | None = None,
) -> Quote:
    """Work out what to refund for one cancellation request."""
    processed_at = processed_at or request.requested_at_ist
    prior = prior_state or PriorState.empty(request.booking_id)
    trace: list[TraceStep] = []
    flags: set[Flag] = set()
    assumptions: list[str] = []
    errors: list[str] = []

    # ---------------------------------------------------------------- 1. validate
    booking = snapshot.bookings.get(request.booking_id)
    if booking is None:
        return _invalid(
            request, processed_at, settings,
            [f"booking {request.booking_id} does not exist"],
        )

    owned = snapshot.components_by_booking.get(request.booking_id, ())
    if request.cancels_everything:
        requested_ids = list(owned)
        trace.append(
            TraceStep(
                step="1. Read the request",
                detail=f"Cancel ALL - every one of the {len(owned)} components on "
                f"{booking.booking_id}.",
            )
        )
    else:
        requested_ids = []
        for component_id in request.requested_component_ids:
            if component_id not in snapshot.components:
                errors.append(f"component {component_id} does not exist")
            elif component_id not in owned:
                errors.append(
                    f"component {component_id} belongs to "
                    f"{snapshot.components[component_id].booking_id}, not {booking.booking_id}"
                )
            else:
                requested_ids.append(component_id)
        trace.append(
            TraceStep(
                step="1. Read the request",
                detail="Cancel " + ", ".join(request.requested_component_ids),
            )
        )
    if errors:
        return _invalid(request, processed_at, settings, errors, booking.customer)

    requested = set(requested_ids)
    request_utc = to_utc(request.requested_at_ist)
    request_date_ist = request.requested_at_ist.date()

    trace.append(
        TraceStep(
            step="2. Fix the clock",
            detail=(
                f"Requested {request.requested_at_ist:%d %b %Y %H:%M} IST "
                f"({request_utc:%H:%M} UTC). Every deadline below is measured from "
                f"this instant, converted into the service city's own time zone."
            ),
            value=request_utc.isoformat(),
        )
    )

    # ------------------------------------------------- 2. evaluate every component
    component_quotes: list[ComponentQuote] = []
    for component_id in owned:
        component = snapshot.components[component_id]
        policy = snapshot.policies.get(component.supplier_id)
        if policy is None:
            errors.append(f"no policy configured for {component.supplier_id}")
            continue
        component_quotes.append(
            evaluate_component(
                component=component,
                booking=booking,
                policy=policy,
                request_utc=request_utc,
                request_date_ist=request_date_ist,
                fx=snapshot.fx,
                timezones=snapshot.timezones,
                settings=settings,
                reason=request.reason,
                requested=component_id in requested,
                already_cancelled=component_id in prior.cancelled_component_ids,
            )
        )
    if errors:
        return _invalid(request, processed_at, settings, errors, booking.customer)

    by_id = {cq.component_id: cq for cq in component_quotes}
    cancelled = [cq for cq in component_quotes if cq.cancelled]
    cancelled_ids = tuple(cq.component_id for cq in cancelled)

    already_cancelled_here = sorted(requested & set(prior.cancelled_component_ids))
    used_here = sorted(
        cid for cid in requested
        if cid not in prior.cancelled_component_ids and by_id[cid].already_used
    )

    for cq in component_quotes:
        flags.update(f for f in cq.flags if f is not Flag.OVERLAPPING_REQUEST)
    if already_cancelled_here:
        flags.add(Flag.OVERLAPPING_REQUEST)

    # --------------------------------------------------- 3. duplicate / overlap
    if already_cancelled_here and not cancelled:
        return _duplicate(
            request=request,
            booking=booking,
            processed_at=processed_at,
            settings=settings,
            component_quotes=tuple(component_quotes),
            prior=prior,
            snapshot=snapshot,
            trace=trace,
            duplicate_of=_earliest_prior_request(prior, already_cancelled_here),
            already=already_cancelled_here,
        )

    if used_here:
        trace.append(
            TraceStep(
                step="3. Drop what cannot be cancelled",
                detail=(
                    f"{len(used_here)} component(s) have already happened and stay on "
                    f"the booking: {', '.join(used_here)}."
                ),
            )
        )
    if already_cancelled_here:
        trace.append(
            TraceStep(
                step="3. Drop what cannot be cancelled",
                detail=(
                    f"{len(already_cancelled_here)} component(s) were already cancelled "
                    f"by an earlier request and are not charged twice: "
                    f"{', '.join(already_cancelled_here)}."
                ),
            )
        )

    # ------------------------------------------------------------- 4. aggregate
    cancelled_value = sum((cq.sell_price_inr for cq in cancelled), ZERO)
    prior_cancelled_value = sum(
        (
            snapshot.components[cid].sell_price_inr
            for cid in prior.cancelled_component_ids
            if cid in snapshot.components
        ),
        ZERO,
    )
    cancelled_value_all = cancelled_value + prior_cancelled_value
    retained_value = booking.total_value_inr - cancelled_value_all

    charges = [cq.customer_charge_inr for cq in cancelled]
    supplier_charges = total(charges)
    known_charges = total_known(charges)
    unknown_ids = tuple(cq.component_id for cq in cancelled if cq.customer_charge_inr is None)
    unknown_sell = sum((by_id[cid].sell_price_inr for cid in unknown_ids), ZERO)

    charge_range = None
    if unknown_ids:
        charge_range = ChargeRange(
            minimum=known_charges,
            maximum=known_charges + unknown_sell,
            unknown_component_ids=unknown_ids,
        )

    if settings.unknown_charge_settlement == "optimistic":
        settle_charges = known_charges
    else:
        settle_charges = known_charges + unknown_sell

    trace.append(
        TraceStep(
            step="4. Add up what is being cancelled",
            detail=(
                f"{len(cancelled)} component(s) cancelled, worth "
                f"{fmt_inr(cancelled_value)} at the price the customer paid. "
                f"{fmt_inr(retained_value)} of the booking is retained."
            ),
            value=str(cancelled_value),
        )
    )
    if unknown_ids:
        trace.append(
            TraceStep(
                step="5. Supplier charges",
                detail=(
                    f"{fmt_inr(known_charges)} of charges are known. "
                    f"{len(unknown_ids)} component(s) cannot be determined "
                    f"({', '.join(unknown_ids)}), so the total is somewhere between "
                    f"{fmt_inr(charge_range.minimum)} and {fmt_inr(charge_range.maximum)}. "
                    f"The figures below use {fmt_inr(settle_charges)}, the "
                    f"{settings.unknown_charge_settlement} end - do not quote them."
                ),
                value=f"{charge_range.minimum}..{charge_range.maximum}",
            )
        )
    else:
        trace.append(
            TraceStep(
                step="5. Supplier charges",
                detail=f"Suppliers keep {fmt_inr(supplier_charges)} in total.",
                value=str(supplier_charges),
            )
        )

    # ----------------------------------------------------------- 5. the PYT fee
    raw_fee = pyt_fee(cancelled_value, settings)
    fee, fee_was_capped = cap_fee(raw_fee, cancelled_value, settle_charges, settings)
    if fee_was_capped:
        flags.add(Flag.FEE_CAPPED)

    fee_detail = (
        f"{fee_rate_for(cancelled_value)}% of {fmt_inr(cancelled_value)} "
        f"= {fmt_inr(raw_fee)}"
        if settings.fee_slab_mode == "flat"
        else f"banded slabs on {fmt_inr(cancelled_value)} = {fmt_inr(raw_fee)}"
    )
    if fee_was_capped:
        fee_detail += (
            f", held down to {fmt_inr(fee)} so our own fee does not leave the "
            f"customer owing us money (cancelled value minus supplier charges is "
            f"{fmt_inr(max(ZERO, cancelled_value - settle_charges))})"
        )
    trace.append(
        TraceStep(
            step="6. Pickyourtrail fee",
            detail=(
                fee_detail
                + ". The fee is charged on everything cancelled, including the "
                "non-refundable parts."
            ),
            value=str(fee),
        )
    )

    # ------------------------------------------------------------- 6. settlement
    counted_payments = [
        p for p in snapshot.payments_for(booking.booking_id)
        if p.payment_date <= processed_at.date()
    ]
    amount_paid = sum((p.amount_inr for p in counted_payments), ZERO)
    late_payments = [p for p in counted_payments if p.payment_date > request_date_ist]
    if late_payments:
        flags.add(Flag.LATE_PAYMENT)

    charges_all = prior.charges_levied + prior.fees_levied + settle_charges

    cash, credit, workings = settle(
        amount_paid=amount_paid,
        booking_total=booking.total_value_inr,
        cancelled_value_all=cancelled_value_all,
        charges_all=charges_all,
        fee_this_request=fee,
        prior=prior,
    )
    if cash.balance_due > ZERO or credit.balance_due > ZERO:
        flags.add(Flag.BALANCE_DUE)

    trace.append(
        TraceStep(
            step="7. Settle the ledger",
            detail=(
                f"Held {fmt_inr(workings['held'])} "
                f"(paid {fmt_inr(amount_paid)} across {len(counted_payments)} payment(s)"
                + (
                    f", less {fmt_inr(prior.refunds_issued)} already refunded"
                    if prior.refunds_issued
                    else ""
                )
                + f"). Retained services take {fmt_inr(workings['retained'])}, "
                f"charges take {fmt_inr(charges_all)}"
                + (
                    f" (including {fmt_inr(prior.charges_levied + prior.fees_levied)} "
                    "from earlier cancellations on this booking)"
                    if (prior.charges_levied or prior.fees_levied)
                    else ""
                )
                + f", our fee takes {fmt_inr(fee)}."
            ),
            value=str(workings["net_cash"]),
        )
    )
    trace.append(
        TraceStep(
            step="8. The two options",
            detail=(
                f"Cash refund {fmt_inr(cash.refund)}"
                + (f" with {fmt_inr(cash.balance_due)} still due" if cash.balance_due else "")
                + f". Credit note {fmt_inr(credit.refund)}"
                + (
                    f" with {fmt_inr(credit.balance_due)} still due"
                    if credit.balance_due
                    else ""
                )
                + f" - {fmt_inr(credit.refund - cash.refund)} more, because the "
                f"Pickyourtrail fee is waived on a credit note."
            ),
            value=str(cash.refund),
        )
    )

    # ------------------------------------------------- 7. pax check and insurance
    for cq in cancelled:
        match = _PAX_IN_DESCRIPTION.search(cq.description)
        if match and int(match.group(1)) != booking.travellers:
            flags.add(Flag.PAX_MISMATCH)

    if any(
        cq.type in INSURANCE_SUPPLIER_TYPES for cq in component_quotes
    ) and _reason_may_be_claimable(request.reason):
        flags.add(Flag.INSURANCE_CLAIM_POSSIBLE)

    # ------------------------------------------------------- 8. status and notes
    if not cancelled:
        status = Status.NEEDS_REVIEW
        trace.append(
            TraceStep(
                step="9. Status",
                detail="Nothing on this request can be cancelled, so there is nothing "
                "to refund. Needs a human to reply to the customer.",
            )
        )
    elif flags & REVIEW_FLAGS:
        status = Status.NEEDS_REVIEW
    else:
        status = Status.READY

    assumptions = _assumptions(
        flags=flags,
        settings=settings,
        cancelled=cancelled,
        fee_was_capped=fee_was_capped,
        charge_range=charge_range,
        late_payments=bool(late_payments),
    )

    expiry = add_months(processed_at.date(), settings.credit_note_validity_months)

    return Quote(
        request_id=request.request_id,
        booking_id=booking.booking_id,
        customer=booking.customer,
        processed_at=processed_at,
        requested_at_ist=request.requested_at_ist,
        reason=request.reason,
        components=tuple(component_quotes),
        cancelled_component_ids=cancelled_ids,
        excluded_component_ids=tuple(used_here) + tuple(already_cancelled_here),
        cancelled_value=cancelled_value,
        retained_value=retained_value,
        supplier_charges=supplier_charges,
        charge_range=charge_range,
        amount_paid=amount_paid,
        refunds_already_issued=prior.refunds_issued,
        prior_charges_and_fees=prior.charges_levied + prior.fees_levied,
        cash=cash,
        credit=credit,
        credit_note_expiry=expiry,
        status=status,
        flags=tuple(sorted(flags, key=lambda f: f.value)),
        assumptions=tuple(assumptions),
        trace=tuple(trace),
    )


# --------------------------------------------------------------------------- #
# terminal outcomes
# --------------------------------------------------------------------------- #

def _invalid(
    request: CancellationRequest,
    processed_at: datetime,
    settings: Settings,
    errors: list[str],
    customer: str = "",
) -> Quote:
    nil = Settlement(refund=ZERO, balance_due=ZERO, pyt_fee=ZERO)
    return Quote(
        request_id=request.request_id,
        booking_id=request.booking_id,
        customer=customer,
        processed_at=processed_at,
        requested_at_ist=request.requested_at_ist,
        reason=request.reason,
        components=(),
        cancelled_component_ids=(),
        excluded_component_ids=(),
        cancelled_value=ZERO,
        retained_value=ZERO,
        supplier_charges=None,
        amount_paid=ZERO,
        refunds_already_issued=ZERO,
        prior_charges_and_fees=ZERO,
        cash=nil,
        credit=nil,
        credit_note_expiry=add_months(
            processed_at.date(), settings.credit_note_validity_months
        ),
        status=Status.INVALID,
        flags=(),
        assumptions=(),
        trace=(
            TraceStep(
                step="1. Read the request",
                detail="The request could not be read against the booking data.",
            ),
        ),
        errors=tuple(errors),
    )


def _duplicate(
    *,
    request: CancellationRequest,
    booking,
    processed_at: datetime,
    settings: Settings,
    component_quotes: tuple[ComponentQuote, ...],
    prior: PriorState,
    snapshot: Snapshot,
    trace: list[TraceStep],
    duplicate_of: str | None,
    already: list[str],
) -> Quote:
    """Everything asked for was already cancelled. Settle nothing."""
    nil = Settlement(refund=ZERO, balance_due=ZERO, pyt_fee=ZERO)
    pointer = f" by {duplicate_of}" if duplicate_of else ""
    trace.append(
        TraceStep(
            step="3. Duplicate check",
            detail=(
                f"All {len(already)} component(s) in this request were already "
                f"cancelled{pointer}. Nothing further is charged and nothing further "
                f"is refunded - the earlier request already settled this."
            ),
            value=duplicate_of,
        )
    )
    prior_cancelled_value = sum(
        (
            snapshot.components[cid].sell_price_inr
            for cid in prior.cancelled_component_ids
            if cid in snapshot.components
        ),
        ZERO,
    )
    amount_paid = sum(
        (
            p.amount_inr
            for p in snapshot.payments_for(booking.booking_id)
            if p.payment_date <= processed_at.date()
        ),
        ZERO,
    )
    return Quote(
        request_id=request.request_id,
        booking_id=booking.booking_id,
        customer=booking.customer,
        processed_at=processed_at,
        requested_at_ist=request.requested_at_ist,
        reason=request.reason,
        components=component_quotes,
        cancelled_component_ids=(),
        excluded_component_ids=tuple(already),
        cancelled_value=ZERO,
        retained_value=booking.total_value_inr - prior_cancelled_value,
        supplier_charges=ZERO,
        amount_paid=amount_paid,
        refunds_already_issued=prior.refunds_issued,
        prior_charges_and_fees=prior.charges_levied + prior.fees_levied,
        cash=nil,
        credit=nil,
        credit_note_expiry=add_months(
            processed_at.date(), settings.credit_note_validity_months
        ),
        status=Status.DUPLICATE,
        flags=(Flag.OVERLAPPING_REQUEST,),
        assumptions=(
            "A-15 A request whose every component was already cancelled is treated as "
            "a duplicate and settles nothing, rather than charging the customer twice.",
        ),
        trace=tuple(trace),
        duplicate_of=duplicate_of,
    )


def _earliest_prior_request(prior: PriorState, component_ids: list[str]) -> str | None:
    pointers = sorted(
        {
            prior.cancelled_by_request[cid]
            for cid in component_ids
            if cid in prior.cancelled_by_request
        }
    )
    return pointers[0] if pointers else None


# --------------------------------------------------------------------------- #
# notes for the agent
# --------------------------------------------------------------------------- #

_CLAIMABLE_HINTS = (
    "medical",
    "hospital",
    "hospitalised",
    "hospitalized",
    "doctor",
    "bed rest",
    "health",
    "illness",
    "not feeling well",
    "death",
    "bereavement",
    "passed away",
)


def _reason_may_be_claimable(reason: str) -> bool:
    lowered = (reason or "").lower()
    return any(hint in lowered for hint in _CLAIMABLE_HINTS)


def _assumptions(
    *,
    flags: set[Flag],
    settings: Settings,
    cancelled: list[ComponentQuote],
    fee_was_capped: bool,
    charge_range: ChargeRange | None,
    late_payments: bool,
) -> list[str]:
    """The assumptions that actually bore on this quote, in plain words."""
    notes: list[str] = []

    if settings.charge_basis == "sell_price" and any(
        cq.raw_charge_currency == "INR" and cq.customer_charge_inr for cq in cancelled
    ):
        notes.append(
            "A-01 Percentage charges are taken on what the customer paid us for the "
            "component, not on our cost price."
        )
    if Flag.CHARGE_CAPPED in flags:
        notes.append(
            "A-02 A supplier charge came out higher than the component's price and was "
            "capped there; a supplier cannot keep more than the customer paid."
        )
    if fee_was_capped:
        notes.append(
            "A-04 The Pickyourtrail fee was reduced so our own fee cannot leave the "
            "customer owing us money. This deviates from the older hand calculations, "
            "which allowed a negative refund."
        )
    if Flag.FX_FALLBACK in flags:
        notes.append(
            "A-12 No FX rate was published for the request date, so the most recent "
            "earlier rate was used. A later rate was not knowable at the time."
        )
    if Flag.ASSUMED_ISSUED in flags:
        notes.append(
            "A-09 Visa, insurance and issued tickets are assumed already submitted or "
            "issued, because the booking is weeks old by now."
        )
    if Flag.VISA_STATUS_UNKNOWN in flags:
        notes.append(
            "A-11 The reason suggests the visa may never have been submitted, so the "
            "visa charge is left undetermined rather than assumed at 100%."
        )
    if Flag.PARTIALLY_USED in flags:
        notes.append(
            "A-10 Services whose date and time have passed cannot be cancelled. Visa "
            "and insurance count as used once the departure date has passed."
        )
    if charge_range is not None:
        notes.append(
            f"A-07 At least one charge could not be determined. The settlement figures "
            f"use the {settings.unknown_charge_settlement} end of the range "
            f"({fmt_inr(charge_range.minimum)} to {fmt_inr(charge_range.maximum)}); "
            f"they are an internal working figure, not a number to quote."
        )
    if late_payments:
        notes.append(
            "A-13 A payment dated after the cancellation request is still counted "
            "towards what the customer has paid. Worth confirming it was intended."
        )
    if Flag.BALANCE_DUE in flags:
        notes.append(
            "A-14 The booking is not fully paid, so charges exceed the money held and "
            "the customer owes the difference. Nothing is auto-chased."
        )
    notes.append(
        f"A-05 A credit note is valid for {settings.credit_note_validity_months} months "
        "from today and waives the Pickyourtrail fee."
    )
    return notes


# --------------------------------------------------------------------------- #
# ordered replay
# --------------------------------------------------------------------------- #

def quote_all(
    snapshot: Snapshot,
    settings: Settings,
    processed_at: datetime | None = None,
    requests: tuple[CancellationRequest, ...] | None = None,
) -> list[Quote]:
    """Quote every request in ``requested_at_ist`` order, carrying state forward.

    Order is the whole point: CR-9005 can only be recognised as a duplicate of
    CR-9004 if CR-9004 has already been folded into the booking's state. The
    per-booking state accumulates cancelled components, supplier charges, fees
    levied and refunds issued.

    ``processed_at`` defaults to each request's own timestamp, so a batch run is
    reproducible. Pass an explicit instant to process the whole queue as of one
    moment (which is what the "payments counted up to processing time" rule
    needs when an agent works a backlog).
    """
    states: dict[str, PriorState] = {}
    results: list[Quote] = []
    for request in sorted(
        requests if requests is not None else snapshot.requests,
        key=lambda r: (r.requested_at_ist, r.request_id),
    ):
        prior = states.get(request.booking_id) or PriorState.empty(request.booking_id)
        result = quote(
            request,
            snapshot,
            settings,
            prior_state=prior,
            processed_at=processed_at or request.requested_at_ist,
        )
        states[request.booking_id] = prior.after(result, settings.prior_refund_option)
        results.append(result)
    return results


def default_processed_at(snapshot: Snapshot) -> datetime:
    """A deterministic "now" for a batch run: the day after the data ends, 10:00 IST.

    An agent working a backlog processes every request at one instant, and the
    "count payments up to processing time" rule needs that instant to be real.
    Deriving it from the data rather than the wall clock keeps the batch
    reproducible: run it next March and the numbers do not move.

    It also matters for CR-9001, where the customer paid 1,05,150 on 8 December,
    a week after their 1 December cancellation request. Processed as of 19
    December that payment is money we hold, so it counts towards the refund and
    raises LATE_PAYMENT. Processed as of the request instant it would not exist
    yet, and the booking would look unpaid.
    """
    latest_request = max(r.requested_at_ist for r in snapshot.requests)
    latest_payment = max(p.payment_date for p in snapshot.payments)
    day_after = max(latest_request.date(), latest_payment) + timedelta(days=1)
    return datetime.combine(
        day_after, time(10, 0), tzinfo=snapshot.timezones.request_tz
    )
