"""Pydantic models for the refund engine.

Design notes that matter for correctness:

* Every money field is ``Decimal``. The validators coerce from ``str`` and
  ``int`` and reject ``float`` outright, so a float cannot leak in through a
  CSV loader or a test fixture.
* ``Optional[Decimal]`` means "we could not determine this", never zero. Zero
  means the supplier charges nothing.
* ``Quote`` is a snapshot of one decision: given these inputs at this instant,
  here is the number and here is the reasoning. It is fully serialisable, which
  is what makes the trace file possible.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from engine.money import dec


# --------------------------------------------------------------------------- #
# scalar types
# --------------------------------------------------------------------------- #

def _as_decimal(value: Any) -> Any:
    if isinstance(value, float):
        raise TypeError("money must not come from a float; use a string")
    if isinstance(value, (str, int)):
        return dec(value)
    return value


def _as_optional_decimal(value: Any) -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return _as_decimal(value)


Money = Annotated[Decimal, BeforeValidator(_as_decimal)]
MaybeMoney = Annotated[Decimal | None, BeforeValidator(_as_optional_decimal)]


class Basis(StrEnum):
    HOURS = "HOURS"
    CALENDAR_DAYS = "CALENDAR_DAYS"
    ANYTIME = "ANYTIME"
    BEFORE_DEPARTURE = "BEFORE_DEPARTURE"


class ChargeType(StrEnum):
    PERCENT = "PERCENT"
    FIXED = "FIXED"
    NONE = "NONE"
    UNKNOWN = "UNKNOWN"


class Unit(StrEnum):
    COMPONENT = "COMPONENT"
    PASSENGER = "PASSENGER"


class Confidence(StrEnum):
    CLEAR = "CLEAR"
    VAGUE = "VAGUE"
    MISSING = "MISSING"


class Status(StrEnum):
    """One status per request, resolved by priority (highest first)."""

    INVALID = "INVALID"
    DUPLICATE = "DUPLICATE"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    READY = "READY"

    @property
    def priority(self) -> int:
        return _STATUS_PRIORITY[self]


_STATUS_PRIORITY = {
    Status.INVALID: 0,
    Status.DUPLICATE: 1,
    Status.NEEDS_REVIEW: 2,
    Status.READY: 3,
}


class Flag(StrEnum):
    PARTIALLY_USED = "PARTIALLY_USED"
    BALANCE_DUE = "BALANCE_DUE"
    MISSING_POLICY = "MISSING_POLICY"
    AMBIGUOUS_POLICY = "AMBIGUOUS_POLICY"
    FX_FALLBACK = "FX_FALLBACK"
    LATE_PAYMENT = "LATE_PAYMENT"
    ASSUMED_ISSUED = "ASSUMED_ISSUED"
    VISA_STATUS_UNKNOWN = "VISA_STATUS_UNKNOWN"
    CHARGE_CAPPED = "CHARGE_CAPPED"
    FEE_CAPPED = "FEE_CAPPED"
    NEAR_BOUNDARY = "NEAR_BOUNDARY"
    PAX_MISMATCH = "PAX_MISMATCH"
    GOODWILL_SUGGESTED = "GOODWILL_SUGGESTED"
    INSURANCE_CLAIM_POSSIBLE = "INSURANCE_CLAIM_POSSIBLE"
    OVERLAPPING_REQUEST = "OVERLAPPING_REQUEST"


#: Plain-English gloss for every flag, shown to agents in the UI.
FLAG_MEANINGS: dict[Flag, str] = {
    Flag.PARTIALLY_USED: "Some of what the customer asked to cancel has already happened, so it cannot be cancelled.",
    Flag.BALANCE_DUE: "After charges, the customer owes Pickyourtrail money rather than the other way round.",
    Flag.MISSING_POLICY: "A supplier never sent us a cancellation policy, so their charge is unknown.",
    Flag.AMBIGUOUS_POLICY: "A supplier's policy names a deadline but not an amount, so their charge is unknown.",
    Flag.FX_FALLBACK: "No FX rate was published for the request date, so the most recent earlier rate was used.",
    Flag.LATE_PAYMENT: "A payment landed after the cancellation request. Check it was meant to go through.",
    Flag.ASSUMED_ISSUED: "Visa, insurance or ticket assumed already issued or submitted, so charged in full.",
    Flag.VISA_STATUS_UNKNOWN: "The reason suggests the visa may never have been submitted. Confirm before quoting.",
    Flag.CHARGE_CAPPED: "A supplier's charge came out above what the customer paid, so it was capped at the sell price.",
    Flag.FEE_CAPPED: "The Pickyourtrail fee was reduced so that our own fee does not put the customer in debt to us.",
    Flag.NEAR_BOUNDARY: "The request sits close to a policy deadline. Worth double-checking the clock.",
    Flag.PAX_MISMATCH: "The traveller count on the booking disagrees with the component description.",
    Flag.GOODWILL_SUGGESTED: "The reason given may warrant a goodwill gesture. A human decides, not the engine.",
    Flag.INSURANCE_CLAIM_POSSIBLE: "The booking has travel insurance and the reason may be claimable.",
    Flag.OVERLAPPING_REQUEST: "Part of this request was already cancelled by an earlier request on the same booking.",
}


# --------------------------------------------------------------------------- #
# policy registry
# --------------------------------------------------------------------------- #

class PolicyWindow(BaseModel):
    """One time band in a supplier's cancellation policy.

    Bounds are expressed as "amount of time before the service", so a larger
    number is further ahead of the service and therefore cheaper. ``min_before``
    is the free-cancellation side; ``max_before`` is the charged side.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    basis: Basis
    min_before: MaybeMoney = None
    max_before: MaybeMoney = None
    min_inclusive: bool = True
    max_inclusive: bool = False
    charge_type: ChargeType
    value: Money = Decimal("0")
    currency: str | None = None
    unit: Unit = Unit.COMPONENT
    source_clause: str

    @field_validator("source_clause")
    @classmethod
    def _clause_present(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("every window must carry the source clause it came from")
        return v.strip()

    def model_post_init(self, _ctx: Any) -> None:
        if self.charge_type is ChargeType.FIXED and not self.currency:
            raise ValueError(f"FIXED window needs a currency: {self.source_clause!r}")
        if self.charge_type is ChargeType.PERCENT and not (
            Decimal("0") <= self.value <= Decimal("100")
        ):
            raise ValueError(f"percentage out of range: {self.value}")
        if self.basis in (Basis.ANYTIME, Basis.BEFORE_DEPARTURE) and (
            self.min_before is not None or self.max_before is not None
        ):
            raise ValueError(f"{self.basis} windows cannot carry time bounds")

    # -- description ------------------------------------------------------- #

    @property
    def unit_word(self) -> str:
        return "day" if self.basis is Basis.CALENDAR_DAYS else "hour"

    def describe_window(self) -> str:
        """Plain words for the band itself, e.g. "3 to 7 days before"."""
        if self.basis is Basis.ANYTIME:
            return "at any time"
        if self.basis is Basis.BEFORE_DEPARTURE:
            return "before departure"
        word = self.unit_word
        lo, hi = self.min_before, self.max_before
        if lo is not None and hi is not None:
            return f"{_plain(lo)} to {_plain(hi)} {word}s before"
        if lo is not None:
            if self.min_inclusive:
                return f"{_plain(lo)} {word}s or more before"
            return f"more than {_plain(lo)} {word}s before"
        if hi is not None:
            qualifier = "or less" if self.max_inclusive else "less than"
            if self.max_inclusive:
                return f"{_plain(hi)} {word}s {qualifier} before"
            return f"{qualifier} {_plain(hi)} {word}s before"
        return "at any time"

    def describe_charge(self) -> str:
        if self.charge_type is ChargeType.NONE:
            return "no charge"
        if self.charge_type is ChargeType.UNKNOWN:
            return "charge not stated"
        if self.charge_type is ChargeType.PERCENT:
            return f"{_plain(self.value)}% of the price"
        per = "per passenger" if self.unit is Unit.PASSENGER else "per item"
        return f"{self.currency} {_plain(self.value)} {per}"


def _plain(value: Decimal) -> str:
    """Render a Decimal without scientific notation: 50 not 5E+1."""
    if value == value.to_integral_value():
        return str(int(value))
    return format(value.normalize(), "f")


class SupplierPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    supplier_id: str
    name: str
    type: str
    contract_currency: str | None = None
    windows: tuple[PolicyWindow, ...]
    confidence: Confidence
    source_text: str = ""
    version: str = ""
    assumed_issued: bool = False

    @property
    def is_missing(self) -> bool:
        return self.confidence is Confidence.MISSING

    @property
    def is_vague(self) -> bool:
        return self.confidence is Confidence.VAGUE


# --------------------------------------------------------------------------- #
# snapshot of the source data
# --------------------------------------------------------------------------- #

class Booking(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    booking_id: str
    customer: str
    booking_date: date
    departure_date: date
    return_date: date
    destination: str
    travellers: int = Field(gt=0)
    total_value_inr: Money


class Component(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    component_id: str
    booking_id: str
    type: str
    description: str
    supplier_id: str
    supplier_name: str
    city: str
    service_date: date
    service_time_local: str | None = None
    nights: int | None = None
    supplier_cost: Money
    supplier_currency: str
    sell_price_inr: Money

    @property
    def has_service_time(self) -> bool:
        return bool(self.service_time_local and self.service_time_local.strip())


class Payment(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    payment_id: str
    booking_id: str
    payment_date: date
    amount_inr: Money
    mode: str


class FxRate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    date: date
    currency: str
    inr_per_unit: Money


class CancellationRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str
    booking_id: str
    requested_at_ist: datetime
    cancel: str
    reason: str = ""

    @property
    def cancels_everything(self) -> bool:
        return self.cancel.strip().upper() == "ALL"

    @property
    def requested_component_ids(self) -> tuple[str, ...]:
        if self.cancels_everything:
            return ()
        parts = [p.strip() for p in self.cancel.replace(";", ",").split(",")]
        return tuple(p for p in parts if p)


class Snapshot(BaseModel):
    """Everything the engine is allowed to see. Built by the loaders."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    bookings: dict[str, Booking]
    components: dict[str, Component]
    components_by_booking: dict[str, tuple[str, ...]]
    payments: tuple[Payment, ...]
    fx: Any                       # engine.fx.FxTable
    requests: tuple[CancellationRequest, ...]
    policies: dict[str, SupplierPolicy]
    timezones: Any                # engine.timeutil.TimezoneRegistry
    validation_report: Any = None  # engine.validation.ValidationReport

    def booking_components(self, booking_id: str) -> tuple[Component, ...]:
        ids = self.components_by_booking.get(booking_id, ())
        return tuple(self.components[cid] for cid in ids)

    def payments_for(self, booking_id: str) -> tuple[Payment, ...]:
        return tuple(p for p in self.payments if p.booking_id == booking_id)

    def requests_in_order(self) -> tuple[CancellationRequest, ...]:
        return tuple(sorted(self.requests, key=lambda r: (r.requested_at_ist, r.request_id)))


# --------------------------------------------------------------------------- #
# engine output
# --------------------------------------------------------------------------- #

class ComponentQuote(BaseModel):
    model_config = ConfigDict(frozen=True)

    component_id: str
    type: str
    description: str
    supplier_id: str
    supplier_name: str
    city: str
    timezone: str

    service_local: datetime
    service_utc: datetime
    hours_before: Decimal
    days_before: int

    sell_price_inr: Money
    supplier_cost: Money
    supplier_currency: str

    window_basis: Basis | None = None
    window_description: str | None = None
    window_charge_description: str | None = None
    source_clause: str | None = None
    policy_confidence: Confidence

    raw_charge_supplier_ccy: MaybeMoney = None
    raw_charge_currency: str | None = None
    raw_charge_inr: MaybeMoney = None
    customer_charge_inr: MaybeMoney = None

    fx_rate: MaybeMoney = None
    fx_date_used: date | None = None

    already_used: bool = False
    cancelled: bool = False
    explanation: str
    flags: tuple[Flag, ...] = ()

    @property
    def charge_is_unknown(self) -> bool:
        return self.cancelled and self.customer_charge_inr is None


class Settlement(BaseModel):
    model_config = ConfigDict(frozen=True)

    refund: Money
    balance_due: Money
    pyt_fee: Money


class ChargeRange(BaseModel):
    """Bounds on the supplier charge when at least one component is unknown."""

    model_config = ConfigDict(frozen=True)

    minimum: Money
    maximum: Money
    unknown_component_ids: tuple[str, ...]


class TraceStep(BaseModel):
    model_config = ConfigDict(frozen=True)

    step: str
    detail: str
    value: str | None = None


class Quote(BaseModel):
    model_config = ConfigDict(frozen=True)

    request_id: str
    booking_id: str
    customer: str
    processed_at: datetime
    requested_at_ist: datetime
    reason: str

    components: tuple[ComponentQuote, ...]
    cancelled_component_ids: tuple[str, ...]
    excluded_component_ids: tuple[str, ...]

    cancelled_value: Money
    retained_value: Money
    supplier_charges: MaybeMoney = None
    charge_range: ChargeRange | None = None

    amount_paid: Money
    refunds_already_issued: Money
    prior_charges_and_fees: Money

    cash: Settlement
    credit: Settlement
    credit_note_expiry: date

    status: Status
    flags: tuple[Flag, ...] = ()
    assumptions: tuple[str, ...] = ()
    trace: tuple[TraceStep, ...] = ()

    duplicate_of: str | None = None
    errors: tuple[str, ...] = ()

    # -- convenience ------------------------------------------------------- #

    @property
    def cancelled_components(self) -> tuple[ComponentQuote, ...]:
        return tuple(c for c in self.components if c.cancelled)

    @property
    def difference_cash_vs_credit(self) -> Decimal:
        return self.credit.refund - self.cash.refund

    def has_flag(self, flag: Flag) -> bool:
        return flag in self.flags


class PriorState(BaseModel):
    """What earlier requests on the same booking have already done.

    The engine is pure, so this is handed in rather than looked up. ``run_all``
    and the Streamlit app both build it by replaying requests in time order.
    """

    model_config = ConfigDict(frozen=True)

    booking_id: str
    cancelled_component_ids: frozenset[str] = frozenset()
    cancelled_by_request: dict[str, str] = Field(default_factory=dict)
    charges_levied: Money = Decimal("0")
    fees_levied: Money = Decimal("0")
    refunds_issued: Money = Decimal("0")

    @classmethod
    def empty(cls, booking_id: str) -> "PriorState":
        return cls(booking_id=booking_id)

    def after(self, quote: Quote, refund_option: str = "cash") -> "PriorState":
        """Fold a completed quote into the running state for this booking."""
        if quote.status in (Status.DUPLICATE, Status.INVALID):
            return self
        settlement = quote.credit if refund_option == "credit" else quote.cash
        return PriorState(
            booking_id=self.booking_id,
            cancelled_component_ids=self.cancelled_component_ids
            | frozenset(quote.cancelled_component_ids),
            cancelled_by_request={
                **self.cancelled_by_request,
                **{cid: quote.request_id for cid in quote.cancelled_component_ids},
            },
            charges_levied=self.charges_levied + (quote.supplier_charges or Decimal("0")),
            fees_levied=self.fees_levied + settlement.pyt_fee,
            refunds_issued=self.refunds_issued + settlement.refund,
        )


class Settings(BaseModel):
    """config/settings.yaml, schema-validated."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int = 1
    charge_basis: str = "sell_price"
    cap_charge_at_sell_price: bool = True
    fee_slab_mode: str = "flat"
    cap_fee_at_refundable: bool = True
    credit_note_validity_months: int = 12
    near_boundary_hours: Money = Decimal("2")
    unknown_charge_settlement: str = "conservative"
    prior_refund_option: str = "cash"
    assume_visa_submitted: bool = True
    assume_insurance_issued: bool = True
    visa_insurance_used_after_departure: bool = True
    visa_not_submitted_phrases: tuple[str, ...] = ()

    @field_validator("charge_basis")
    @classmethod
    def _basis(cls, v: str) -> str:
        if v not in ("sell_price", "supplier_cost"):
            raise ValueError("charge_basis must be sell_price or supplier_cost")
        return v

    @field_validator("fee_slab_mode")
    @classmethod
    def _slab(cls, v: str) -> str:
        if v not in ("flat", "banded"):
            raise ValueError("fee_slab_mode must be flat or banded")
        return v

    @field_validator("unknown_charge_settlement")
    @classmethod
    def _unknown(cls, v: str) -> str:
        if v not in ("conservative", "optimistic"):
            raise ValueError("unknown_charge_settlement must be conservative or optimistic")
        return v

    @field_validator("prior_refund_option")
    @classmethod
    def _prior(cls, v: str) -> str:
        if v not in ("cash", "credit"):
            raise ValueError("prior_refund_option must be cash or credit")
        return v
