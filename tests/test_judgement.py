"""The judgement layer: reasons, goodwill, and the message figure-check."""

from __future__ import annotations

import os
from decimal import Decimal

import pytest

from engine.models import Flag, Status
from engine.quote import default_processed_at, quote_all
from judgement.explain import (
    RewriteOutcome,
    build_message,
    check_rewrite,
    figures_in,
    rewrite_tone,
)
from judgement.goodwill import (
    RULES,
    Judgement,
    apply_judgement,
    booking_has_insurance,
    judge_quote,
    suggest,
    with_fee_waived,
)
from judgement.reasons import (
    CATEGORIES,
    ReasonCategory,
    classify,
    classify_with_keywords,
    classify_with_llm,
)


@pytest.fixture(scope="module")
def results(snapshot, settings):
    return {
        q.request_id: q
        for q in quote_all(snapshot, settings, processed_at=default_processed_at(snapshot))
    }


# --------------------------------------------------------------------------- #
# reasons
# --------------------------------------------------------------------------- #

class TestKeywordClassifier:
    @pytest.mark.parametrize("reason, expected", [
        ("Medical emergency.", ReasonCategory.MEDICAL),
        ("Father hospitalised, cannot travel.", ReasonCategory.MEDICAL),
        ("Wife advised bed rest by doctor.", ReasonCategory.MEDICAL),
        ("Health issues, doctor advised against travel.", ReasonCategory.MEDICAL),
        ("Not feeling well, want to skip the boat tour.", ReasonCategory.MEDICAL),
        ("Death in the family. Need to fly back immediately.", ReasonCategory.BEREAVEMENT),
        ("Schengen visa appointment delayed, won't make it in time.", ReasonCategory.VISA),
        ("Work commitment came up.", ReasonCategory.WORK),
        ("Work commitment came up, cannot take leave.", ReasonCategory.WORK),
        ("Wedding in the family got preponed.", ReasonCategory.FAMILY_EVENT),
        ("Change of plans.", ReasonCategory.CHANGE_OF_PLANS),
        ("Flight timings don't suit us anymore.", ReasonCategory.CHANGE_OF_PLANS),
        ("Want to drop this part of the trip, rest stays.", ReasonCategory.CHANGE_OF_PLANS),
        ("Personal reasons.", ReasonCategory.CHANGE_OF_PLANS),
        ("Found a better deal elsewhere.", ReasonCategory.BETTER_DEAL),
    ])
    def test_every_reason_in_the_pack_classifies_as_expected(self, reason, expected):
        assert classify_with_keywords(reason).category is expected

    def test_a_death_outranks_the_mention_of_family(self):
        """"Death in the family" is a bereavement, not a family event."""
        result = classify_with_keywords("Death in the family. Need to fly back.")
        assert result.category is ReasonCategory.BEREAVEMENT

    def test_an_unrecognised_reason_falls_to_other_rather_than_guessing(self):
        assert classify_with_keywords("Mercury is in retrograde.").category is (
            ReasonCategory.OTHER
        )

    def test_an_empty_reason_is_other(self):
        assert classify_with_keywords("").category is ReasonCategory.OTHER
        assert classify_with_keywords("   ").category is ReasonCategory.OTHER

    def test_classification_is_case_insensitive(self):
        assert classify_with_keywords("MEDICAL EMERGENCY").category is (
            ReasonCategory.MEDICAL
        )

    def test_the_matched_phrase_is_recorded_so_an_agent_can_judge_it(self):
        result = classify_with_keywords("Father hospitalised, cannot travel.")
        assert result.matched == "hospital"
        assert result.method == "keywords"

    def test_the_result_is_always_one_of_the_eight_categories(self, snapshot):
        for request in snapshot.requests:
            assert classify_with_keywords(request.reason).category.value in CATEGORIES

    def test_every_category_has_a_goodwill_rule(self):
        for category in ReasonCategory:
            assert category in RULES, category


class TestLlmPathIsOptional:
    def test_with_no_api_key_it_falls_back_to_keywords_and_says_so(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        result = classify("Medical emergency.", use_llm=True)
        assert result.category is ReasonCategory.MEDICAL
        assert result.method == "keywords"
        assert "ANTHROPIC_API_KEY not set" in result.note

    def test_use_llm_false_never_touches_the_network(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-a-real-key")
        result = classify("Medical emergency.", use_llm=False)
        assert result.method == "keywords"

    def test_an_llm_failure_falls_back_rather_than_raising(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-a-real-key")

        class Boom:
            def __init__(self, **_):
                raise RuntimeError("no network here")

        import judgement.reasons as module

        monkeypatch.setitem(
            __import__("sys").modules, "anthropic", type("m", (), {"Anthropic": Boom})
        )
        result = module.classify_with_llm("Medical emergency.")
        assert result.category is ReasonCategory.MEDICAL
        assert result.method == "llm-failed-fell-back-to-keywords"
        assert "no network here" in result.note

    def test_an_out_of_list_answer_is_rejected(self, monkeypatch):
        """A model that invents a category must not get one through."""
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-a-real-key")

        class Block:
            type = "text"
            text = '{"category": "customer_was_abducted"}'

        class Response:
            content = [Block()]

        class Messages:
            def create(self, **_):
                return Response()

        class Client:
            def __init__(self, **_):
                self.messages = Messages()

        import judgement.reasons as module

        monkeypatch.setitem(
            __import__("sys").modules, "anthropic", type("m", (), {"Anthropic": Client})
        )
        result = module.classify_with_llm("Something unusual.")
        assert result.method == "llm-failed-fell-back-to-keywords"
        assert "not in the allowed list" in result.note

    def test_a_valid_answer_is_accepted_and_marked_as_llm(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-a-real-key")

        class Block:
            type = "text"
            text = 'Sure thing. {"category": "bereavement"}'

        class Response:
            content = [Block()]

        class Messages:
            def create(self, **_):
                return Response()

        class Client:
            def __init__(self, **_):
                self.messages = Messages()

        import judgement.reasons as module

        monkeypatch.setitem(
            __import__("sys").modules, "anthropic", type("m", (), {"Anthropic": Client})
        )
        result = module.classify_with_llm("A loss in the family.")
        assert result.category is ReasonCategory.BEREAVEMENT
        assert result.method == "llm"


# --------------------------------------------------------------------------- #
# goodwill
# --------------------------------------------------------------------------- #

class TestGoodwillRules:
    def test_medical_offers_a_fee_waiver_a_credit_note_and_a_supplier_ask(self, results):
        judgement = judge_quote(results["CR-9018"], use_llm=False)
        headlines = [s.headline for s in judgement.goodwill]
        assert any("Waive the Pickyourtrail cancellation fee" in h for h in headlines)
        assert any("credit note" in h for h in headlines)
        assert any("waiver, with documentation" in h for h in headlines)

    def test_bereavement_is_treated_the_same_as_medical(self, results):
        judgement = judge_quote(results["CR-9010"], use_llm=False)
        assert judgement.category is ReasonCategory.BEREAVEMENT
        assert judgement.offers_fee_waiver

    def test_an_insured_booking_gets_the_claim_pointer(self, results):
        judgement = judge_quote(results["CR-9018"], use_llm=False)
        assert booking_has_insurance(results["CR-9018"])
        assert any("TravelSure" in s.headline for s in judgement.goodwill)

    def test_an_uninsured_medical_case_gets_no_claim_pointer(self, results):
        """PYT-26131 has no insurance line, so there is nothing to claim on."""
        judgement = judge_quote(results["CR-9008"], use_llm=False)
        assert judgement.category is ReasonCategory.MEDICAL
        assert not booking_has_insurance(results["CR-9008"])
        assert not any("TravelSure" in s.headline for s in judgement.goodwill)

    def test_visa_and_work_lead_with_new_dates(self, results):
        for request_id in ("CR-9003", "CR-9006", "CR-9015"):
            judgement = judge_quote(results[request_id], use_llm=False)
            assert judgement.goodwill[0].headline.startswith("Offer new dates")

    def test_better_deal_and_change_of_plans_get_standard_policy_only(self, results):
        for request_id in ("CR-9013", "CR-9011", "CR-9016"):
            judgement = judge_quote(results[request_id], use_llm=False)
            assert not judgement.offers_fee_waiver
            assert all("Waive" not in s.headline for s in judgement.goodwill)

    def test_no_suggestion_ever_waives_a_supplier_charge(self):
        for suggestions in RULES.values():
            for suggestion in suggestions:
                assert "supplier charge" not in suggestion.headline.lower()
                text = (suggestion.headline + suggestion.detail).lower()
                assert "waive the supplier" not in text

    def test_a_fee_waiver_is_not_offered_when_there_is_no_fee(self, results):
        """CR-9020's fee was already capped to zero."""
        assert results["CR-9020"].cash.pyt_fee == Decimal("0")
        judgement = judge_quote(results["CR-9020"], use_llm=False)
        assert not judgement.offers_fee_waiver

    def test_re_dating_is_not_suggested_once_the_trip_has_started(self, results):
        assert results["CR-9010"].has_flag(Flag.PARTIALLY_USED)
        judgement = judge_quote(results["CR-9010"], use_llm=False)
        assert all("new dates" not in s.headline for s in judgement.goodwill)

    def test_a_duplicate_gets_no_suggestions_at_all(self, results):
        judgement = judge_quote(results["CR-9005"], use_llm=False)
        assert judgement.goodwill == ()

    def test_every_request_in_the_pack_produces_a_judgement(self, results):
        for result in results.values():
            judgement = judge_quote(result, use_llm=False)
            assert isinstance(judgement, Judgement)
            assert judgement.category.value in CATEGORIES
            assert judgement.message.strip()


class TestSuggestionsAreOnlySuggestions:
    def test_applying_a_judgement_changes_no_figure(self, results):
        for result in results.values():
            judgement = judge_quote(result, use_llm=False)
            after = apply_judgement(result, judgement)
            assert after.cash == result.cash
            assert after.credit == result.credit
            assert after.cancelled_value == result.cancelled_value
            assert after.supplier_charges == result.supplier_charges

    def test_applying_a_judgement_only_adds_advisory_flags(self, results):
        result = results["CR-9018"]
        judgement = judge_quote(result, use_llm=False)
        after = apply_judgement(result, judgement)
        added = set(after.flags) - set(result.flags)
        assert added <= {Flag.GOODWILL_SUGGESTED, Flag.INSURANCE_CLAIM_POSSIBLE}
        assert after.has_flag(Flag.GOODWILL_SUGGESTED)


class TestAcceptingAFeeWaiver:
    def test_the_fee_goes_to_zero_and_the_refund_rises_by_exactly_that_much(self, results):
        before = results["CR-9018"]
        after = with_fee_waived(before)
        assert after.cash.pyt_fee == Decimal("0")
        moved = (after.cash.refund - after.cash.balance_due) - (
            before.cash.refund - before.cash.balance_due
        )
        assert moved == before.cash.pyt_fee

    def test_supplier_charges_are_untouched(self, results):
        before = results["CR-9009"]
        after = with_fee_waived(before)
        assert after.supplier_charges == before.supplier_charges
        assert [c.customer_charge_inr for c in after.cancelled_components] == [
            c.customer_charge_inr for c in before.cancelled_components
        ]

    def test_the_waived_figure_matches_the_credit_note(self, results):
        """Waiving the fee on cash makes it worth the same as a credit note."""
        before = results["CR-9009"]
        after = with_fee_waived(before)
        assert after.cash.refund == before.credit.refund

    def test_the_adjustment_is_labelled_in_the_trace(self, results):
        after = with_fee_waived(results["CR-9018"])
        last = after.trace[-1]
        assert last.step == "Goodwill adjustment"
        assert "not the policy outcome" in last.detail
        assert "not ours to waive" in last.detail

    def test_a_balance_due_shrinks_but_charges_can_still_leave_one(self, results):
        before = results["CR-9018"]
        assert before.cash.balance_due > Decimal("0")
        after = with_fee_waived(before)
        assert after.cash.balance_due < before.cash.balance_due
        assert after.has_flag(Flag.BALANCE_DUE)

    def test_waiving_a_zero_fee_is_a_no_op(self, results):
        before = results["CR-9020"]
        assert before.cash.pyt_fee == Decimal("0")
        assert with_fee_waived(before) is before

    def test_the_waiver_never_produces_a_negative_refund(self, results):
        for result in results.values():
            after = with_fee_waived(result)
            assert after.cash.refund >= Decimal("0")
            assert after.cash.balance_due >= Decimal("0")


# --------------------------------------------------------------------------- #
# the message and the figure check
# --------------------------------------------------------------------------- #

class TestTemplateMessage:
    def test_every_figure_in_the_message_comes_from_the_quote(self, results):
        for result in results.values():
            message = build_message(result)
            quoted = figures_in(message)
            allowed = {
                result.cancelled_value,
                result.cash.refund,
                result.cash.balance_due,
                result.cash.pyt_fee,
                result.credit.refund,
                result.credit.balance_due,
                result.difference_cash_vs_credit,
            }
            if result.supplier_charges is not None:
                allowed.add(result.supplier_charges)
            if result.charge_range is not None:
                allowed.add(result.charge_range.minimum)
            for component in result.cancelled_components:
                if component.customer_charge_inr is not None:
                    allowed.add(component.customer_charge_inr)
            for figure in quoted:
                assert figure in allowed, (result.request_id, figure)

    def test_the_message_offers_both_options_when_there_is_a_refund(self, results):
        message = build_message(results["CR-9002"])
        assert "A refund of" in message
        assert "A credit note for" in message

    def test_the_credit_note_expiry_is_shown(self, results):
        message = build_message(results["CR-9002"])
        assert results["CR-9002"].credit_note_expiry.strftime("%d %B %Y") in message

    def test_a_balance_due_is_stated_plainly_rather_than_as_a_refund(self, results):
        message = build_message(results["CR-9011"])
        assert "still outstanding" in message
        assert "A refund of" not in message

    def test_an_undetermined_charge_is_never_presented_as_final(self, results):
        message = build_message(results["CR-9014"])
        assert "still being confirmed" in message
        assert "before anything is processed" in message

    def test_used_services_are_explained(self, results):
        message = build_message(results["CR-9010"])
        assert "already taken place" in message

    def test_a_duplicate_says_it_is_already_handled(self, results):
        message = build_message(results["CR-9005"])
        assert "already" in message
        assert "nothing further to pay" in message

    def test_the_bereavement_opener_does_not_thank_the_customer(self, results):
        message = build_message(results["CR-9010"], "bereavement")
        assert "so sorry for your loss" in message
        assert "Thank you for letting us know" not in message

    def test_the_category_changes_no_figure_in_the_message(self, results):
        result = results["CR-9018"]
        plain = figures_in(build_message(result))
        for category in (c.value for c in ReasonCategory):
            assert figures_in(build_message(result, category)) == plain

    def test_the_message_is_short(self, results):
        for result in results.values():
            assert len(build_message(result).split()) < 400, result.request_id


class TestFigureCheckOnRewrite:
    TEMPLATE = (
        "You have two options:\n"
        "- A refund of Rs 20,760 back to the way you paid.\n"
        "- A credit note for Rs 25,290, valid until 19 December 2027. "
        "We waive our cancellation fee on a credit note, which is why it is "
        "Rs 4,530 more."
    )

    def test_a_faithful_rewrite_is_accepted(self):
        rewritten = (
            "There are two ways we can do this. We can send Rs 20,760 straight "
            "back to your card, or hold Rs 25,290 as a credit note you can use "
            "until 19 December 2027 - that is Rs 4,530 more, because we drop our "
            "fee on credit notes."
        )
        outcome = check_rewrite(self.TEMPLATE, rewritten)
        assert outcome.used_rewrite is True
        assert outcome.text == rewritten

    def test_a_changed_figure_is_rejected_and_the_template_stands(self):
        rewritten = self.TEMPLATE.replace("Rs 20,760", "Rs 20,670")
        outcome = check_rewrite(self.TEMPLATE, rewritten)
        assert outcome.used_rewrite is False
        assert outcome.text == self.TEMPLATE
        assert "20,760" in outcome.reason and "20,670" in outcome.reason

    def test_an_invented_figure_is_rejected(self):
        rewritten = self.TEMPLATE + " We can also throw in Rs 500 of credit."
        outcome = check_rewrite(self.TEMPLATE, rewritten)
        assert outcome.used_rewrite is False
        assert "invented" in outcome.reason

    def test_a_dropped_figure_is_rejected(self):
        rewritten = "You have two options: a refund of Rs 20,760, or a credit note."
        outcome = check_rewrite(self.TEMPLATE, rewritten)
        assert outcome.used_rewrite is False
        assert "dropped" in outcome.reason

    def test_a_repeated_figure_must_stay_repeated(self):
        """Figures are compared as a multiset, so count matters as well as value."""
        template = "Refund Rs 0 in cash, or Rs 0 as a credit note."
        collapsed = "Either way the amount is Rs 0."
        assert check_rewrite(template, collapsed).used_rewrite is False

    def test_an_empty_rewrite_is_rejected(self):
        outcome = check_rewrite(self.TEMPLATE, "   ")
        assert outcome.used_rewrite is False
        assert "empty" in outcome.reason

    def test_rounding_a_figure_is_still_a_changed_figure(self):
        rewritten = self.TEMPLATE.replace("Rs 20,760", "Rs 21,000")
        assert check_rewrite(self.TEMPLATE, rewritten).used_rewrite is False

    @pytest.mark.parametrize("text, expected", [
        ("Rs 1,05,150", [Decimal("105150")]),
        ("INR 500 and ₹600", [Decimal("500"), Decimal("600")]),
        ("Rs 0", [Decimal("0")]),
        ("no money here", []),
    ])
    def test_figure_extraction_handles_the_formats_we_emit(self, text, expected):
        assert sorted(figures_in(text).elements()) == sorted(expected)

    def test_the_rewrite_of_every_real_message_would_be_checked(self, results):
        """A no-op rewrite must pass, so the checker is not vacuously strict."""
        for result in results.values():
            message = build_message(result)
            assert check_rewrite(message, message).used_rewrite is True


class TestRewriteIsOptional:
    def test_with_no_api_key_the_template_is_returned_unchanged(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        outcome = rewrite_tone("Refund Rs 100.")
        assert outcome.used_rewrite is False
        assert outcome.text == "Refund Rs 100."
        assert "ANTHROPIC_API_KEY not set" in outcome.reason

    def test_use_llm_false_short_circuits(self):
        outcome = rewrite_tone("Refund Rs 100.", use_llm=False)
        assert outcome.used_rewrite is False
        assert isinstance(outcome, RewriteOutcome)

    def test_a_network_failure_returns_the_template(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-a-real-key")

        class Boom:
            def __init__(self, **_):
                raise RuntimeError("down")

        monkeypatch.setitem(
            __import__("sys").modules, "anthropic", type("m", (), {"Anthropic": Boom})
        )
        outcome = rewrite_tone("Refund Rs 100.")
        assert outcome.used_rewrite is False
        assert outcome.text == "Refund Rs 100."

    def test_an_llm_that_changes_a_figure_is_overruled(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-a-real-key")

        class Block:
            type = "text"
            text = "Great news, your refund is Rs 999!"

        class Response:
            content = [Block()]

        class Messages:
            def create(self, **_):
                return Response()

        class Client:
            def __init__(self, **_):
                self.messages = Messages()

        monkeypatch.setitem(
            __import__("sys").modules, "anthropic", type("m", (), {"Anthropic": Client})
        )
        outcome = rewrite_tone("Refund Rs 100.")
        assert outcome.used_rewrite is False
        assert outcome.text == "Refund Rs 100."
        assert "invented" in outcome.reason
