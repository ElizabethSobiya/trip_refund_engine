# Approach

## Problem framing

An agent on a cancellation call needs two things, in this order: the right
number, and a sentence explaining it that survives being read back to the
customer. A tool that produces only the first is a liability, because the agent
will be asked "why only that much?" and will have nothing to say.

So I treated explainability as a correctness requirement, not a feature. Every
charge carries the supplier clause it came from, the clock reading it was
measured against, and the arithmetic in between. If the tool cannot produce that
chain, it does not produce a number either — it says so and routes the case to a
human.

The second framing decision: this is a money system, and money systems fail
quietly. A wrong refund does not throw an exception. It just leaves and gets
noticed a month later by a customer or an auditor. That pushed almost every
design choice towards making wrongness loud: unknowns that refuse to collapse to
zero, invariants asserted across every settings combination, and a second
implementation of three cases that shares no code with the first.

## How I modelled it

Four layers, with one rule about what may cross between them.

**Data in.** Loaders read the CSVs and YAML, validate, and build an immutable
`Snapshot`. This is the only code that touches the filesystem. It sits behind a
`Repository` interface so the CSV pack can become a database or an internal API
without the engine noticing.

**Policies as data, not code.** All 31 supplier policies live in
`config/policies.yaml` as structured time windows — a basis (hours, calendar
days, anytime, before departure), bounds, inclusivity on each bound, a charge
type, and the clause it was read from. Encoding them as `if` statements would
have buried the one thing a reviewer needs to check: that what the engine
believes matches what the supplier wrote. A test asserts every `source_clause`
is a verbatim substring of `supplier_policies.md`, so the registry cannot drift
into paraphrase.

**A pure engine.** `quote(request, snapshot, settings, prior_state) -> Quote`.
No file reads, no global state, no `datetime.now()`. The processing instant is
passed in. That is what makes a quote reproducible: the same inputs give the same
number and the same trace in March that they gave today, which is the only
version of this that is any use when a refund is disputed months later.

**Judgement last, and separate.** The reason category, goodwill suggestions and
customer message sit outside the engine and cannot change a figure. The engine
never sees why the customer cancelled — only what they cancelled and when.

The one rule crossing all four layers: **an unknown charge is `None`, never
`0`.** Zero means the supplier charges nothing. `None` means we cannot determine
it. `money.total()` returns `None` if any part is `None`, which is what stops
"we don't know" decaying into "it's free" somewhere between a component and a
settlement.

## Key decisions and why

**Percentages come off the sell price.** The customer paid ₹30,370 for that
hotel; telling them the supplier kept half means ₹15,185. A charge computed on
our THB cost price is a number they have never seen and cannot check. Worked
example 3 confirms the basis — ₹15,185 is exactly half the sell price and
nothing like half the 10,400 THB cost.

**Hours and days are different measurements, and I kept them different.**
`hours_before` is elapsed real time in UTC. `days_before` is a date difference
taken in the *service city's* calendar, because "3 days before check-in" is
something a hotel reads off a calendar, not a 72-hour stopwatch. CR-9020 is the
case that pays for this distinction: the Phi Phi tour looks 24.5 hours away on
the wall clock and is exactly 23 hours away in UTC, which is the difference
between free and ₹13,790.

**Half-even rounding was derived, not chosen.** Example 5 records a fee of
1,992.50 as 1,992. Example 4 records 693.50 as 694. Half-up explains the second
and not the first; half-down the first and not the second. `ROUND_HALF_EVEN` is
the only mode that produces both, so the data decided this and I wrote a test
asserting the reasoning rather than just the result.

**I capped our own fee, and said so loudly.** Worked example 4 produces a refund
of −₹694: Universal Studios kept the whole ticket, and our 5% on top left the
customer owing us money for the privilege of having been charged in full. I
disagree with that outcome, so the fee is capped at what is actually left. This
is the one place the engine knowingly departs from the hand calculations, so it
is behind a setting, documented as A-04, and asserted in tests *both ways* —
capped by default, and reproducing −694 exactly when the setting is off. A
deviation nobody can switch off or reproduce is not a decision, it is a bug with
good intentions.

Supplier charges are never capped away, and never waived by a goodwill gesture.
That money has gone to a hotel in Phuket. Our fee is ours to set; theirs is not.

**Undetermined charges settle pessimistically.** A `Quote` has to carry a
settlement, so some number appears even when a charge is unknown. I settle at the
worst case — charge assumed at 100% — so the true answer can only ever be better
for the customer. Nobody gets told a figure and then handed less. The range is
reported alongside it and the status is `NEEDS_REVIEW`, with the working figure
labelled unquotable in the trace, the banner and the message.

## What I noticed in the data

Fourteen findings are listed with row IDs in `ASSUMPTIONS.md`. The five that
changed the design:

**The time zone trap is live, not hypothetical.** CR-9020 is one hour the wrong
side of a deadline, and only in UTC. Any implementation comparing wall clocks
gets it wrong and gets it wrong silently.

**Two suppliers cannot be priced from their own terms.** SUP-299 (Krabi Kayak)
sent no policy at all. SUP-109 (Alpine Lodge) sent "Cancellation charges apply
within 7 days of arrival" — a deadline with no rate, which is worse than
nothing, because it looks like a policy. Both return `None`. Three of the four
review cases come from these two rows.

**Emirates' fee currency is not its contract currency.** Every Emirates row is
priced in INR; the policy text says USD 150 per passenger. Reading the contract
currency would have charged ₹300 instead of ₹27,300. The fee currency comes from
the policy wording, so that is where the registry reads it from.

**Eight bookings have paid only their first instalment.** Three of them cancel,
and all three come out owing us money rather than being refunded. The ledger is
retained-first for this reason — money held pays for what the customer keeps,
then supplier charges, then our fee — and a negative result is shown to the agent
as a balance due and left there. The tool does not chase anyone.

**One customer paid a week after asking to cancel.** CR-9001: ₹1,05,150 on 8
December against a 1 December request. The money is ours to refund, so it counts;
but a payment arriving after a cancellation is odd enough to flag. This is also
why the batch processes at a derived instant rather than at each request's own
timestamp — at the request instant that payment does not exist yet, and the
booking looks unpaid by ₹92,154.

## How I verified it

**The worked examples are the specification.** All five reproduce to the rupee,
and not only on the total — every component charge is asserted individually,
because matching a total by accident is easy and matching eight lines is not.

**Invariants over cases.** Case tests catch the bugs I thought of. 32 invariants
catch the ones I did not: no negative refund, no refund exceeding money held, a
credit note never worse than cash, unknown totals always forcing review, the
ledger identity tying back. These run across all eight combinations of the
assumption settings, because an invariant that only holds on the defaults is not
an invariant.

**A second implementation.** `tools/independent_check.py` recomputes CR-9002,
CR-9008 and CR-9017 from the raw CSVs with the policies transcribed by hand and
no imports from `engine/`. If it agreed with the engine because it shared code
with the engine, it would be proving nothing. The three cases were picked to hit
different machinery — all three fee slabs, a 30% partial band, a per-passenger
USD fee on an INR contract, and a retained-value partial cancellation. All 21
figures agree, and the check runs inside `pytest` so it cannot rot.

**The UI is tested, not just eyeballed.** Streamlit's `AppTest` renders every
page, and the case page for all 21 requests, asserting no exceptions. A duplicate
with no cancellable components and a case with an undetermined charge render down
different branches, and both are covered.

417 tests, about ten seconds.

## Use of AI

I wrote the specification; Claude Code wrote the implementation; I verified the
output. Being plain about that split matters more than looking impressive.

The engineering that is mine is the brief: the four-layer architecture, the
phase plan, the data model, the settings design, the rule that unknown is not
zero, and the test list — including naming the specific cases that would catch a
careless implementation (CR-9020's time zones, CR-9005's duplicate, the fee
cliff boundaries, the fee-cap deviation asserted both ways). Several constraints
exist precisely because an AI was going to write the code: a pure engine with no
hidden state, no floats anywhere in a money path, every policy window carrying
its source clause, and an independent recheck sharing no code with the thing it
checks. Those are guardrails against plausible-looking wrongness, which is the
characteristic failure mode of generated code.

Two places AI appears in the product itself, both optional and both fenced. The
reason classifier can call Claude, but it is sent the reason string and nothing
else, its answer is validated against a fixed list of eight categories, and
every failure mode falls back to keyword rules and records that it did so. The
customer message is built by a deterministic template from the Quote's own
figures; an LLM may soften the wording, and the rewrite is accepted only if the
multiset of rupee figures is byte-identical. Change, invent, drop or collapse a
figure and the rewrite is discarded. With no API key set, the whole thing runs
on keyword rules and a fixed template — which is how it runs by default, and how
every number in `results/` was produced.

No model decides a charge, a fee, or a refund. The goodwill mapping is a table
in a file, so the same case always produces the same offer.

## What I'd do next

**Chase two suppliers.** The tool already says exactly who and what it is worth:
SUP-109's missing rate is blocking ₹91,290 twice over, and SUP-299's missing
policy ₹11,470. Three of four review cases close the moment those arrive.

**Put the ₹1 lakh fee cliff in front of the business.** A cancelled value of
₹1,00,000 attracts a ₹5,000 fee and ₹1,00,001 attracts ₹3,000, so one rupee of
cancelled value is worth ₹2,000 to a customer who finds it. Nothing in this pack
lands near the edge; something eventually will. `fee_slab_mode: banded` is
implemented and one setting away.

**Persist the per-booking state.** It is currently replayed from scratch on
every run, which is correct and reproducible but will not survive a real queue
where refunds are actually issued between requests. That is what the
`Repository` interface is for, and it also fixes `prior_refund_option` — today
we assume earlier refunds went out as cash because the data does not record
which option the customer took.

**Separate what a policy says we will be charged from what we have actually been
charged.** The engine currently models the former. Reconciling against supplier
invoices is where the remaining money leaks.

**Add an agent audit trail.** Who accepted which goodwill gesture, and on what
evidence. The suggestions are deliberately inert until a human acts, which only
means something if the acting is recorded.

**Give the partial-overlap path real data.** It is covered by constructed tests
only — this pack's single repeat pair is a pure duplicate. The first customer who
drops a hotel on Monday and the rest of the trip on Wednesday will exercise code
no real row has touched.
