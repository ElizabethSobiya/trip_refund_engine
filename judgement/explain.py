"""The customer message.

A deterministic template builds the message from the Quote's own figures. Every
rupee value in the text comes from the Quote, so the message cannot drift from
the calculation.

An LLM may then be asked to soften the wording. The rewrite is accepted only if
every number in it matches the template's numbers exactly - same values, same
multiset, nothing added, nothing dropped. If a single figure moves, the
rewrite is discarded and the template stands. A warmer sentence is worth
having; a wrong number is not.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from engine.models import Flag, Quote, Status
from engine.money import fmt_inr

#: Any rupee figure, with or without Indian digit grouping.
_FIGURE = re.compile(r"(?:Rs|INR|₹)\s*([\d,]+(?:\.\d+)?)")


# --------------------------------------------------------------------------- #
# the template
# --------------------------------------------------------------------------- #

def _component_line(component) -> str:
    label = f"{component.description}"
    if component.customer_charge_inr is None:
        return f"- {label}: the supplier's charge is still being confirmed"
    if component.customer_charge_inr == Decimal("0"):
        return f"- {label}: cancelled at no charge"
    return (
        f"- {label}: the supplier keeps "
        f"{fmt_inr(component.customer_charge_inr)}"
    )


#: Opening line per reason category. This is the one place the reason touches
#: the message, and it touches only the greeting - never a figure, never an
#: option, never an amount. "Thank you for letting us know" is the wrong
#: sentence to send someone who has just had a death in the family.
_OPENERS: dict[str, str] = {
    "bereavement": (
        "We are so sorry for your loss. We have taken care of the cancellation; "
        "here is where it stands, for whenever you are ready to look at it."
    ),
    "medical": (
        "Sorry to hear this, and we hope all is well soon. Here is exactly where "
        "your cancellation stands."
    ),
    "visa": (
        "Sorry the visa has held things up. Here is exactly where your "
        "cancellation stands."
    ),
}
_DEFAULT_OPENER = (
    "Thank you for letting us know. Here is exactly where your cancellation stands."
)


def build_message(quote: Quote, category: str | None = None) -> str:
    """A short, warm, plain-English message built only from the Quote.

    ``category`` selects the opening sentence and nothing else. Every number in
    the message comes from ``quote``, so the message cannot disagree with the
    calculation whatever the category says.
    """
    if quote.status is Status.INVALID:
        return (
            "We could not match this cancellation request to your booking. "
            "Someone from our team will get in touch to sort it out."
        )

    if quote.status is Status.DUPLICATE:
        return (
            f"Hello,\n\n"
            f"We have this cancellation already - it came through a few minutes "
            f"earlier and has been processed. There is nothing further to pay and "
            f"nothing further for you to do. If you have not had the confirmation "
            f"for it, tell us and we will resend it.\n\n"
            f"Thank you,\nPickyourtrail"
        )

    lines: list[str] = ["Hello,", ""]

    if not quote.cancelled_component_ids:
        lines += [
            "We have looked at your cancellation request. Unfortunately the "
            "services you asked about have already taken place, so they cannot "
            "be cancelled now. One of our team will call you to talk through "
            "what we can do.",
            "",
            "Thank you,",
            "Pickyourtrail",
        ]
        return "\n".join(lines)

    lines.append(_OPENERS.get(category or "", _DEFAULT_OPENER))
    lines.append("")

    for component in quote.cancelled_components:
        lines.append(_component_line(component))

    if quote.has_flag(Flag.PARTIALLY_USED):
        kept = [c for c in quote.components if c.already_used]
        lines.append("")
        lines.append(
            f"{len(kept)} service(s) had already taken place by the time you "
            f"wrote to us, so they stay on your booking."
        )

    lines.append("")
    lines.append(
        f"Value of the services cancelled: {fmt_inr(quote.cancelled_value)}"
    )
    if quote.supplier_charges is None and quote.charge_range is not None:
        lines.append(
            f"Supplier charges: still being confirmed with one of the suppliers, "
            f"so far {fmt_inr(quote.charge_range.minimum)}"
        )
    else:
        lines.append(f"Supplier charges: {fmt_inr(quote.supplier_charges)}")
    if quote.cash.pyt_fee > Decimal("0"):
        lines.append(f"Our cancellation fee: {fmt_inr(quote.cash.pyt_fee)}")

    lines.append("")

    if quote.cash.balance_due > Decimal("0"):
        lines.append(
            f"The charges come to more than what has been paid so far, so there "
            f"is {fmt_inr(quote.cash.balance_due)} still outstanding on the "
            f"booking. If you would rather take a credit note, the outstanding "
            f"amount drops to {fmt_inr(quote.credit.balance_due)}, valid until "
            f"{quote.credit_note_expiry:%d %B %Y}."
        )
    else:
        lines.append("You have two options:")
        lines.append(
            f"- A refund of {fmt_inr(quote.cash.refund)} back to the way you paid."
        )
        lines.append(
            f"- A credit note for {fmt_inr(quote.credit.refund)}, valid until "
            f"{quote.credit_note_expiry:%d %B %Y}. We waive our cancellation fee "
            f"on a credit note, which is why it is "
            f"{fmt_inr(quote.difference_cash_vs_credit)} more."
        )

    if quote.status is Status.NEEDS_REVIEW:
        lines.append("")
        lines.append(
            "One figure above is not final yet - we are waiting on a supplier to "
            "confirm their charge. We will come back to you with the exact number "
            "before anything is processed."
        )

    lines.append("")
    lines.append("Just tell us which you would prefer and we will set it going.")
    lines.append("")
    lines.append("Thank you,")
    lines.append("Pickyourtrail")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# the figure check
# --------------------------------------------------------------------------- #

def figures_in(text: str) -> Counter:
    """Every rupee figure in a piece of text, as a multiset of Decimals.

    A multiset rather than a set, because "a refund of Rs 0 or a credit note of
    Rs 0" saying Rs 0 once would be a different statement.
    """
    found: Counter = Counter()
    for raw in _FIGURE.findall(text):
        found[Decimal(raw.replace(",", ""))] += 1
    return found


@dataclass(frozen=True)
class RewriteOutcome:
    text: str
    used_rewrite: bool
    reason: str = ""


def check_rewrite(template: str, rewritten: str) -> RewriteOutcome:
    """Accept a rewrite only if it carries exactly the template's figures."""
    if not rewritten or not rewritten.strip():
        return RewriteOutcome(template, False, "the rewrite came back empty")

    expected = figures_in(template)
    actual = figures_in(rewritten)

    if actual == expected:
        return RewriteOutcome(rewritten, True)

    missing = expected - actual
    added = actual - expected
    parts = []
    if missing:
        parts.append(
            "dropped or changed " + ", ".join(fmt_inr(v) for v in sorted(missing))
        )
    if added:
        parts.append("invented " + ", ".join(fmt_inr(v) for v in sorted(added)))
    return RewriteOutcome(
        template, False, "the rewrite " + " and ".join(parts) + "; kept the template"
    )


_TONE_PROMPT = """Rewrite the message below so it reads more warmly and naturally.

Hard rules:
- Do not change, add or remove any number, amount or date.
- Do not change what is being offered.
- Keep it short. Plain English, no jargon, no marketing language.
- Reply with the rewritten message only, no preamble.

Message:
{message}"""


def rewrite_tone(
    message: str, model: str = "claude-sonnet-5", use_llm: bool = True
) -> RewriteOutcome:
    """Optionally soften the wording, then verify no figure moved.

    Returns the template unchanged if there is no API key, no SDK, a network
    failure, or any discrepancy in the figures.
    """
    if not use_llm:
        return RewriteOutcome(message, False, "LLM rewrite not requested")

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return RewriteOutcome(message, False, "ANTHROPIC_API_KEY not set")

    try:
        import anthropic
    except ImportError:
        return RewriteOutcome(message, False, "anthropic package not installed")

    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model=model,
            max_tokens=1024,
            messages=[
                {"role": "user", "content": _TONE_PROMPT.format(message=message)}
            ],
        )
        text = "".join(
            block.text for block in response.content
            if getattr(block, "type", "") == "text"
        ).strip()
    except Exception as exc:  # noqa: BLE001 - a tone rewrite must never break a quote
        return RewriteOutcome(message, False, f"{type(exc).__name__}: {exc}"[:200])

    return check_rewrite(message, text)
