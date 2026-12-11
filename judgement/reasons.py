"""Classify a cancellation reason into one of eight categories.

Two implementations, same output shape:

  * an Anthropic API call, used only when ANTHROPIC_API_KEY is set. It is sent
    the reason string and nothing else - no customer name, no booking, no
    amounts - and its answer is validated against the fixed category list.
  * keyword rules, which are the default and the fallback.

Whichever ran is recorded on the result, because "the LLM said medical" and
"the word hospital appeared" are different levels of evidence and an agent
reading the case should be able to tell them apart.

The category never changes a number. It selects which goodwill suggestions to
show a human, and nothing else.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from enum import StrEnum


class ReasonCategory(StrEnum):
    MEDICAL = "medical"
    BEREAVEMENT = "bereavement"
    VISA = "visa"
    WORK = "work"
    FAMILY_EVENT = "family_event"
    CHANGE_OF_PLANS = "change_of_plans"
    BETTER_DEAL = "better_deal"
    OTHER = "other"


#: The only values either path may return.
CATEGORIES: tuple[str, ...] = tuple(c.value for c in ReasonCategory)


@dataclass(frozen=True)
class ReasonResult:
    category: ReasonCategory
    method: str          # "llm" | "keywords" | "llm-failed-fell-back-to-keywords"
    matched: str = ""    # the phrase that decided it, for keyword matches
    note: str = ""       # why the LLM path was not used, if it was not


# --------------------------------------------------------------------------- #
# keyword rules
# --------------------------------------------------------------------------- #

# Order matters: bereavement is checked before medical because "death in the
# family. Need to fly back" mentions family too, and the loss is the point.
_RULES: tuple[tuple[ReasonCategory, tuple[str, ...]], ...] = (
    (
        ReasonCategory.BEREAVEMENT,
        (
            "death", "died", "passed away", "bereavement", "funeral",
            "demise", "lost my", "lost our",
        ),
    ),
    (
        ReasonCategory.MEDICAL,
        (
            "medical", "hospital", "hospitalised", "hospitalized", "doctor",
            "bed rest", "surgery", "operation", "illness", "ill ", "unwell",
            "not feeling well", "health issue", "health problem", "health",
            "injury", "injured", "fracture", "advised against travel",
            "pregnan", "accident",
        ),
    ),
    (
        ReasonCategory.VISA,
        ("visa", "schengen", "embassy", "consulate", "appointment delayed", "passport"),
    ),
    (
        ReasonCategory.WORK,
        (
            "work commitment", "work", "office", "cannot take leave",
            "can't take leave", "leave rejected", "leave not approved",
            "project", "client", "job", "shift", "exam", "exams",
        ),
    ),
    (
        ReasonCategory.FAMILY_EVENT,
        (
            "wedding", "marriage", "engagement", "preponed", "postponed to",
            "family function", "family event", "ceremony", "griha", "housewarming",
        ),
    ),
    (
        ReasonCategory.BETTER_DEAL,
        (
            "better deal", "cheaper", "found a better", "lower price",
            "booked elsewhere", "another agent", "better price",
        ),
    ),
    (
        ReasonCategory.CHANGE_OF_PLANS,
        (
            "change of plans", "changed our plans", "changed my plans",
            "plans changed", "timings don't suit", "timings dont suit",
            "no longer suits", "not keen", "dropping", "drop this part",
            "skip", "skipping", "want to drop", "rest stays",
            "personal reasons", "rest of trip as planned",
        ),
    ),
)


def classify_with_keywords(reason: str) -> ReasonResult:
    text = f" {(reason or '').lower().strip()} "
    for category, phrases in _RULES:
        for phrase in phrases:
            if phrase in text:
                return ReasonResult(category, "keywords", matched=phrase.strip())
    return ReasonResult(ReasonCategory.OTHER, "keywords")


# --------------------------------------------------------------------------- #
# optional LLM path
# --------------------------------------------------------------------------- #

_PROMPT = """You are sorting cancellation reasons for a travel agency's support desk.

Classify the reason below into exactly one of these categories:
{categories}

Rules:
- Reply with JSON only: {{"category": "<one of the categories above>"}}
- Use "bereavement" for a death, "medical" for illness or injury.
- Use "family_event" for weddings and similar occasions.
- Use "better_deal" only when a cheaper option elsewhere is mentioned.
- Use "other" if none of them fit.

Reason: {reason}"""

_JSON_BLOCK = re.compile(r"\{.*?\}", re.DOTALL)


def classify_with_llm(reason: str, model: str = "claude-sonnet-5") -> ReasonResult:
    """Ask Claude, then validate the answer against the fixed list.

    Only the reason string leaves this process. Any failure - no key, no
    library, a network error, an unparseable or out-of-list answer - falls back
    to the keyword rules and says so.
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        result = classify_with_keywords(reason)
        return ReasonResult(
            result.category, "keywords", result.matched,
            note="ANTHROPIC_API_KEY not set",
        )

    try:
        import anthropic
    except ImportError:
        result = classify_with_keywords(reason)
        return ReasonResult(
            result.category, "keywords", result.matched,
            note="anthropic package not installed",
        )

    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model=model,
            max_tokens=64,
            messages=[
                {
                    "role": "user",
                    "content": _PROMPT.format(
                        categories="\n".join(f"- {c}" for c in CATEGORIES),
                        reason=reason,
                    ),
                }
            ],
        )
        text = "".join(
            block.text for block in response.content if getattr(block, "type", "") == "text"
        )
        match = _JSON_BLOCK.search(text)
        if not match:
            raise ValueError(f"no JSON in reply: {text[:120]!r}")
        answer = json.loads(match.group(0)).get("category", "")
        if answer not in CATEGORIES:
            raise ValueError(f"category {answer!r} is not in the allowed list")
        return ReasonResult(ReasonCategory(answer), "llm")
    except Exception as exc:  # noqa: BLE001 - any failure must fall back, not crash
        result = classify_with_keywords(reason)
        return ReasonResult(
            result.category,
            "llm-failed-fell-back-to-keywords",
            result.matched,
            note=f"{type(exc).__name__}: {exc}"[:200],
        )


def classify(reason: str, use_llm: bool = True) -> ReasonResult:
    """The entry point. Works with no API key, no network and no SDK."""
    if use_llm and os.environ.get("ANTHROPIC_API_KEY"):
        return classify_with_llm(reason)
    result = classify_with_keywords(reason)
    if use_llm:
        return ReasonResult(
            result.category, "keywords", result.matched,
            note="ANTHROPIC_API_KEY not set",
        )
    return result
