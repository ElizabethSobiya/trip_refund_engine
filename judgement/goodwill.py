"""Goodwill suggestions. Rules only, and never applied by themselves.

Three hard limits, in order of importance:

1. **Nothing here changes a refund.** A suggestion is a sentence shown to an
   agent. The figures move only when a human accepts one, and then the moved
   figures are labelled as a goodwill adjustment rather than quietly replacing
   the policy answer.
2. **Supplier charges are never waived.** That money has left for a hotel in
   Phuket; we cannot give it back on their behalf. Only Pickyourtrail's own fee
   is ours to waive.
3. **No LLM decides this.** The reason category may come from a model, but the
   mapping from category to suggestion is a table in this file, so the same
   case always produces the same offer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from engine.models import Flag, Quote, Settings, Settlement, Snapshot, Status
from engine.money import ZERO, to_rupees
from judgement.reasons import ReasonCategory, ReasonResult, classify


@dataclass(frozen=True)
class GoodwillSuggestion:
    headline: str
    detail: str
    waives_pyt_fee: bool = False
    needs_proof: bool = False


@dataclass(frozen=True)
class Judgement:
    category: ReasonCategory
    method: str
    goodwill: tuple[GoodwillSuggestion, ...] = ()
    message: str = ""
    reason_note: str = ""
    matched_phrase: str = ""

    @property
    def offers_fee_waiver(self) -> bool:
        return any(s.waives_pyt_fee for s in self.goodwill)


# --------------------------------------------------------------------------- #
# the rules
# --------------------------------------------------------------------------- #

_WAIVE_FEE = GoodwillSuggestion(
    headline="Waive the Pickyourtrail cancellation fee",
    detail=(
        "Ours to waive, unlike the supplier charges. Removing it is the single "
        "clearest gesture available and it costs the customer nothing to accept."
    ),
    waives_pyt_fee=True,
)

_PUSH_CREDIT = GoodwillSuggestion(
    headline="Lead with the credit note rather than the cash refund",
    detail=(
        "The credit note is worth more because our fee is waived on it, and it "
        "keeps the trip alive for when they are ready to travel."
    ),
)

_ASK_SUPPLIER = GoodwillSuggestion(
    headline="Ask the suppliers for a waiver, with documentation",
    detail=(
        "Hotels and airlines will often relax a cancellation charge for a "
        "medical certificate or a death certificate. Worth asking before the "
        "customer is told the charge is final."
    ),
    needs_proof=True,
)

_INSURANCE_CLAIM = GoodwillSuggestion(
    headline="Point the customer at their TravelSure policy",
    detail=(
        "This booking includes travel insurance, and cancellation for medical "
        "reasons or a bereavement is usually claimable. The premium itself is "
        "not refundable, so the policy may as well be used."
    ),
    needs_proof=True,
)

_OFFER_NEW_DATES = GoodwillSuggestion(
    headline="Offer new dates before processing a cancellation",
    detail=(
        "The obstacle here is timing rather than the trip itself. Re-dating "
        "avoids the supplier charges entirely where suppliers allow it."
    ),
)

_HIGHLIGHT_CREDIT = GoodwillSuggestion(
    headline="Make sure the customer sees the credit note option",
    detail=(
        "Standard policy applies, but the credit note is worth more than the "
        "cash refund and many customers do not realise it is offered."
    ),
)

#: category -> suggestions, in the order an agent should read them.
RULES: dict[ReasonCategory, tuple[GoodwillSuggestion, ...]] = {
    ReasonCategory.MEDICAL: (_WAIVE_FEE, _PUSH_CREDIT, _ASK_SUPPLIER),
    ReasonCategory.BEREAVEMENT: (_WAIVE_FEE, _PUSH_CREDIT, _ASK_SUPPLIER),
    ReasonCategory.VISA: (_OFFER_NEW_DATES, _PUSH_CREDIT),
    ReasonCategory.WORK: (_OFFER_NEW_DATES, _PUSH_CREDIT),
    ReasonCategory.FAMILY_EVENT: (_OFFER_NEW_DATES, _HIGHLIGHT_CREDIT),
    ReasonCategory.CHANGE_OF_PLANS: (_HIGHLIGHT_CREDIT,),
    ReasonCategory.BETTER_DEAL: (_HIGHLIGHT_CREDIT,),
    ReasonCategory.OTHER: (_HIGHLIGHT_CREDIT,),
}

#: Categories where an insurance claim is worth mentioning.
_CLAIMABLE = frozenset({ReasonCategory.MEDICAL, ReasonCategory.BEREAVEMENT})


def suggest(
    category: ReasonCategory, quote: Quote, has_insurance: bool
) -> tuple[GoodwillSuggestion, ...]:
    """The suggestions for this category, filtered to ones that apply here."""
    suggestions = list(RULES.get(category, (_HIGHLIGHT_CREDIT,)))

    if has_insurance and category in _CLAIMABLE:
        suggestions.append(_INSURANCE_CLAIM)

    # Drop a fee waiver when there is no fee left to waive.
    if quote.cash.pyt_fee <= ZERO:
        suggestions = [s for s in suggestions if not s.waives_pyt_fee]

    # Drop the credit-note pitch when both options come out the same.
    if quote.credit.refund == quote.cash.refund and quote.credit.balance_due == quote.cash.balance_due:
        suggestions = [
            s for s in suggestions
            if s not in (_PUSH_CREDIT, _HIGHLIGHT_CREDIT)
        ]

    # Re-dating is meaningless once the trip has started.
    if quote.has_flag(Flag.PARTIALLY_USED):
        suggestions = [s for s in suggestions if s is not _OFFER_NEW_DATES]

    return tuple(suggestions)


# --------------------------------------------------------------------------- #
# putting it together
# --------------------------------------------------------------------------- #

def booking_has_insurance(quote: Quote) -> bool:
    return any(c.type == "insurance" for c in quote.components)


def judge_quote(
    quote: Quote,
    snapshot: Snapshot | None = None,
    settings: Settings | None = None,
    use_llm: bool = True,
) -> Judgement:
    """Classify the reason, pick suggestions, and draft a customer message."""
    from judgement.explain import build_message

    reason: ReasonResult = classify(quote.reason, use_llm=use_llm)
    suggestions = (
        ()
        if quote.status in (Status.INVALID, Status.DUPLICATE)
        else suggest(reason.category, quote, booking_has_insurance(quote))
    )
    return Judgement(
        category=reason.category,
        method=reason.method,
        goodwill=suggestions,
        message=build_message(quote, reason.category.value),
        reason_note=reason.note,
        matched_phrase=reason.matched,
    )


def apply_judgement(quote: Quote, judgement: Judgement) -> Quote:
    """Add the advisory flags to a quote without touching a single figure.

    The engine stays pure and reason-blind; these two flags are the judgement
    layer's only mark on a quote, and they carry no money with them.
    """
    flags = set(quote.flags)
    if judgement.goodwill:
        flags.add(Flag.GOODWILL_SUGGESTED)
    if any(s is _INSURANCE_CLAIM for s in judgement.goodwill):
        flags.add(Flag.INSURANCE_CLAIM_POSSIBLE)
    return quote.model_copy(
        update={"flags": tuple(sorted(flags, key=lambda f: f.value))}
    )


# --------------------------------------------------------------------------- #
# what accepting a waiver would do
# --------------------------------------------------------------------------- #

def with_fee_waived(quote: Quote) -> Quote:
    """Re-settle the quote as if a human had accepted the fee waiver.

    Only the Pickyourtrail fee moves. Supplier charges are untouched, which is
    the point: this models a gesture we can actually make.

    The result is labelled through the trace and is not a policy answer - the
    UI shows it beside the policy figures, never instead of them.
    """
    if quote.cash.pyt_fee <= ZERO:
        return quote

    waived = quote.cash.pyt_fee
    net_cash = (quote.cash.refund - quote.cash.balance_due) + waived

    from engine.models import TraceStep

    cash = Settlement(
        refund=to_rupees(max(ZERO, net_cash)),
        balance_due=to_rupees(max(ZERO, -net_cash)),
        pyt_fee=ZERO,
    )
    note = TraceStep(
        step="goodwill adjustment",
        detail=(
            f"A human accepted the fee waiver, so the Pickyourtrail fee of "
            f"{waived} has been removed. Supplier charges are unchanged - they "
            f"are not ours to waive. This is a goodwill figure, not the policy "
            f"outcome."
        ),
        value=str(cash.refund),
    )
    flags = set(quote.flags) | {Flag.GOODWILL_SUGGESTED}
    if cash.balance_due > ZERO or quote.credit.balance_due > ZERO:
        flags.add(Flag.BALANCE_DUE)
    elif quote.credit.balance_due == ZERO:
        flags.discard(Flag.BALANCE_DUE)

    return quote.model_copy(
        update={
            "cash": cash,
            "flags": tuple(sorted(flags, key=lambda f: f.value)),
            "trace": quote.trace + (note,),
        }
    )
