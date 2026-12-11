# Assumptions

Every judgement call the engine makes, why it makes it, what evidence backs it,
and which setting changes it. Nothing here is invented policy: where the data
did not say, the engine returns "cannot determine" rather than a number.

Settings live in [`config/settings.yaml`](config/settings.yaml) and are shown
read-only in the app's sidebar.

---

## A-01 — Percentage charges are taken on the sell price

**Rule.** A supplier's percentage charge is that percentage of the component's
`sell_price_inr` — what the customer paid us — with no FX conversion involved.

**Why.** It is what the hand calculations do, and it is the only basis that can
be explained to a customer. They paid ₹30,370 for a hotel; being told the
supplier kept 50% means ₹15,185. A charge computed on our THB cost price would
be a number the customer has never seen.

**Evidence.** Worked example 3, `PYT-26114-C03`: Patong Sands at 50% came to
₹15,185, exactly half of the ₹30,370 sell price. The supplier cost on that row
is 10,400 THB; half of it converted is nowhere near ₹15,185. The same holds for
`PYT-26114-C06` (₹8,910 = half of ₹17,820).

**Setting.** `charge_basis: sell_price | supplier_cost`.

---

## A-02 — A supplier charge is capped at the price the customer paid

**Rule.** `customer_charge = min(raw_charge, sell_price_inr)`. The raw figure is
kept on the quote so an agent can still see what the supplier asked for. Capping
raises `CHARGE_CAPPED`.

**Why.** A fixed fee in a foreign currency can exceed a cheap component's price
once converted — an SGD 200 per-passenger flight fee against a low fare, say.
Charging a customer more than they paid for an item is not defensible, and the
difference would have to be written off anyway.

**Evidence.** No row in the shipped pack actually trips it: every fixed fee
converts to less than its component's sell price. The guard is there because
fare prices and FX both move and the fees do not.

**Setting.** `cap_charge_at_sell_price: true`.

---

## A-03 — One fee rate applies to the whole cancelled value

**Rule.** The slab is chosen by the total cancelled value and that single rate
is applied to all of it. ≤ ₹1,00,000 → 5%; ₹1,00,000–₹2,00,000 → 3%;
> ₹2,00,000 → 1%. Both boundaries are inclusive of the lower slab, reading "Up
to ₹1,00,000" and "₹1,00,000 to ₹2,00,000" as inclusive.

**Why.** It reproduces all five hand calculations. The alternative reading —
each slab charged only on its own slice — is arguably fairer but matches none
of them, so it is available and off by default.

**Evidence.** Example 1: 5% of ₹90,600 = ₹4,530. Example 2: 5% of ₹45,820 =
₹2,291. Example 5: 5% of ₹39,850 = ₹1,992. All flat-rate.

**Setting.** `fee_slab_mode: flat | banded`.

---

## A-04 — The Pickyourtrail fee cannot put the customer in debt to us

**Rule.** The fee is capped at `cancelled_value − supplier_charges`, so it can
reduce a refund to zero but never below it. Capping raises `FEE_CAPPED`.

**Why.** This is a **deliberate deviation** from worked example 4, and the one
place the engine knowingly disagrees with the hand calculations.

In that example a ₹13,870 theme-park ticket was non-refundable, so the supplier
kept all of it, and our 5% fee on top produced a refund of **−₹694**: the
customer owed us ₹694 for the privilege of having been charged in full. Supplier
charges are not ours to forgive — that money has left for Singapore. Our own fee
is ours to set, and a fee that creates a debt out of nothing is a fee that will
generate a complaint, a refund of the fee, and a worse outcome than not charging
it. Capping it is both kinder and cheaper.

**Evidence.** Worked example 4 (`PYT-26115-C04`) shows −694. Two live requests
hit the same shape: CR-9012 (`SUP-202`, non-refundable, ₹16,330) and CR-9020
(`SUP-201` inside 24 hours, ₹13,790). Both would otherwise bill the customer a
fee against a fully retained service.

**Setting.** `cap_fee_at_refundable: true`. Turn it off to reproduce −694
exactly; `tests/test_worked_examples.py` asserts both behaviours.

---

## A-05 — A credit note is worth 12 months and waives our fee

**Rule.** The credit note is the same calculation with the Pickyourtrail fee set
to zero, expiring 12 calendar months from the processing date. Month arithmetic
clamps to the end of a short month. Both options are always shown.

**Why.** Stated in `pyt_cancellation_policy.md`: "If the customer opts for a
credit note, the Pickyourtrail cancellation fee is waived. Credit notes are
valid for 12 months."

**Evidence.** Worked example 3 took the credit note: ₹94,810 − ₹55,415 =
₹39,395, with no fee deducted.

**Setting.** `credit_note_validity_months: 12`.

---

## A-06 — A request within two hours of a deadline is flagged

**Rule.** `NEAR_BOUNDARY` is raised when the request sits within two hours of a
policy window edge. For hour-based policies that is measured against the edge
directly. For day-based policies the edge moves at local midnight in the service
city, so the test is whether midnight is within two hours **and** whether
crossing it would land in a different window.

**Why.** A near-miss is where a time zone error or a clock-rounding mistake
turns into a wrong charge, and it is also where a customer is most likely to
argue. Flagging it costs nothing and gives an agent a reason to check.

**Evidence.** CR-9020 is 23 hours from a 24-hour deadline — one hour the wrong
side of a ₹13,790 charge. CR-9006 is also flagged.

**Setting.** `near_boundary_hours: 2`.

---

## A-07 — An undetermined charge settles at the worst case and is never quoted

**Rule.** Where any charge is `None`, `supplier_charges` is `None`, the full
range is reported (0% to 100% of the affected components' sell price), and the
status is `NEEDS_REVIEW`. The settlement figures still have to be computed from
*something*, and they use the pessimistic end of the range — charge assumed at
100%. They are labelled in the trace, in the customer-facing warning and in the
app as a working number that must not be quoted.

**Why.** An agent needs a figure on screen to reason about, but the one figure
they must not do is promise it. Settling at the pessimistic end means the real
answer can only ever be *better* for the customer, so no one is ever told a
number and then given less.

**Evidence.** CR-9014 (`SUP-299`, no policy on file) ranges ₹62,620–₹74,090.
CR-9007 ranges ₹81,334–₹1,72,624 and CR-9019 ₹1,35,382–₹2,26,672 (`SUP-109`,
vague). CR-9003 ranges ₹72,080–₹93,640 (visa status in doubt).

**Setting.** `unknown_charge_settlement: conservative | optimistic`.

---

## A-08 — Earlier cancellations are assumed to have been refunded as cash

**Rule.** When replaying a booking's history, an earlier request's cash refund
is treated as money already paid out and deducted from what we still hold.

**Why.** The data records no choice of option, and cash is the default an agent
offers. The alternative only matters on a booking with two settled requests, of
which the pack has none (its only repeat pair is a duplicate that settles
nothing).

**Evidence.** `PYT-26122` is the only booking with two requests; CR-9005 is a
duplicate of CR-9004 and pays out nothing, so this assumption does not move any
figure in the shipped pack. It is exercised by a constructed partial-overlap
case in `tests/test_ordering.py`.

**Setting.** `prior_refund_option: cash | credit`.

---

## A-09 — Visa, insurance and issued tickets are assumed already in hand

**Rule.** `SUP-501` (visa), `SUP-601` (insurance) and `SUP-203` (theme-park
tickets) charge 100% and raise `ASSUMED_ISSUED`.

**Why.** Each of those suppliers charges in full *once the thing exists* — "once
the application is submitted", "once the policy is issued", "once issued". Every
booking in the pack was made in November for travel in December or January, so by
the time a cancellation arrives weeks later the paperwork is done. Assuming
otherwise would under-charge on the overwhelming majority of cases.

**Evidence.** Earliest booking date 2026-11-01, earliest cancellation request
2026-12-01 — a month's gap at minimum. Worked example 1 confirms it: the visa on
`PYT-26102-C08` was charged the full ₹4,070.

**Settings.** `assume_visa_submitted`, `assume_insurance_issued`.

---

## A-10 — Services that have already happened cannot be cancelled

**Rule.** A component whose service instant has passed (in UTC) is excluded from
the cancelled set, stays retained, and raises `PARTIALLY_USED`. It is not
charged a cancellation fee, because it was not cancelled.

Visa and insurance need their own test: they carry no service time, so the
general rule would call them used from midnight on the departure date. They
count as used once the **departure date itself** has passed.

**Why.** You cannot cancel a hotel night you have slept in, and the customer
should not pay our cancellation fee on it either. Treating it as retained is the
honest accounting: they got what they paid for.

**Evidence.** CR-9010 (`PYT-26107`) departed 5 December and the request came in
on the 8th, mid-trip. Five components are already used — `C01` through `C04` and
the insurance `C09` — leaving ₹1,02,560 of the ₹1,90,260 booking cancellable.
Notably `C05`, a transfer, is still 30 minutes away and *is* cancellable, at a
charge. CR-9020 (`PYT-26117`) is also mid-trip.

**Setting.** `visa_insurance_used_after_departure: true`.

---

## A-11 — A reason that doubts the visa submission makes the visa charge unknown

**Rule.** If the cancellation reason contains a phrase suggesting the visa
application was never actually submitted, the visa charge becomes `None`, with
`VISA_STATUS_UNKNOWN` and `NEEDS_REVIEW`, instead of the usual 100%.

**Why.** `SUP-501`'s terms are conditional: "non-refundable **once the
application is submitted**". A-09 assumes submission because the booking is old,
but when the customer's own words say the appointment never happened, that
assumption is contradicted by the best evidence available. Charging ₹21,560 for
a visa that was never applied for would be indefensible; assuming it is free
would be a guess in the other direction. So: unknown, and ask.

**Evidence.** CR-9003, `PYT-26111`: "Schengen visa appointment delayed, won't
make it in time." The visa is `PYT-26111-C09` at ₹21,560. Note the insurance on
the same booking is still charged in full — only the visa is in doubt.

**Setting.** `visa_not_submitted_phrases` (a list, so it is tunable without
code).

---

## A-12 — FX falls back to the most recent earlier rate, never a later one

**Rule.** The rate used is the one published on the request date, read in IST.
If that date has no rate, the most recent **earlier** date is used and
`FX_FALLBACK` is raised. INR needs no conversion and never falls back.

**Why.** A rate published tomorrow was not knowable when the customer asked, so
using it would make the refund impossible to reconstruct from what was on the
desk at the time. Walking backwards keeps a quote reproducible.

**Evidence.** The feed is missing **2026-12-13** and **2026-12-25** for all four
currencies. CR-9016 is dated 13 December 21:00 IST and falls back to the 12th.

---

## A-13 — Payments are counted up to the processing time, even if they are late

**Rule.** Every payment dated on or before the processing instant counts towards
what the customer has paid. If any of them is dated after the cancellation
request, `LATE_PAYMENT` is raised.

**Why.** The money is in our account; pretending otherwise would produce a
fictitious balance due and a refund that is too small. But a payment arriving
after a cancellation request is odd enough — an auto-debit that should have been
stopped, a mis-posted instalment — that a human should confirm it before the
refund goes out.

**Evidence.** CR-9001 (`PYT-26150`): the request is dated 1 December, and
`PAY-70064` of ₹1,05,150 landed on 8 December. Counting it makes the booking
fully paid at ₹1,50,210 and produces a ₹12,996 refund. Not counting it would
show a ₹92,154 balance due against a customer who has in fact paid in full.

**Consequence for the batch.** This is why `run_all.py` processes at a derived
instant (19 Dec 2026, the day after the data ends) rather than at each request's
own timestamp — see `engine.quote.default_processed_at`.

---

## A-14 — A part-paid booking shows a balance due, and nothing is chased

**Rule.** The ledger is retained-first: money held pays for what the customer
keeps, then supplier charges, then our fee. A negative result is a balance due,
flagged `BALANCE_DUE`, shown to the agent, and never actioned automatically.

**Why.** Eight bookings in the pack have paid only their first instalment. If
such a customer cancels, supplier charges can exceed the money we hold. The
honest output is "the customer owes us this", and the right handling is a
conversation, not an automated demand.

**Evidence.** CR-9011 (`PYT-26125`): paid ₹1,04,330 of ₹3,47,780, supplier
charges ₹2,25,995 — a balance due of ₹1,25,143. Also CR-9007 (₹81,434) and
CR-9018 (₹28,957). The eight part-paid bookings are `PYT-26116`, `-26125`,
`-26127`, `-26129`, `-26131`, `-26135`, `-26138`, `-26143`.

---

## A-15 — A request whose every component is already cancelled is a duplicate

**Rule.** Requests are processed in `requested_at_ist` order with per-booking
state. If every component in a request has already been cancelled, the status is
`DUPLICATE`, it points at the earlier request, and it settles nothing. If only
some have, those are excluded and `OVERLAPPING_REQUEST` is raised.

**Why.** Two identical requests seven minutes apart is a double-submit, not two
cancellations. Charging a second fee and issuing a second refund would be wrong
in both directions.

**Evidence.** CR-9004 and CR-9005 are both "ALL" on `PYT-26122`, at 18:02 and
18:09 on 4 December, with the same reason. CR-9004 settles (₹1,20,656 refund,
₹2,346 fee); CR-9005 settles nothing.

---

## A-16 — Boundary wording decides who pays on the exact deadline

**Rule.** Read consistently across all 31 policies:

| Wording | Exactly X is |
|---|---|
| "until X" / "up to X" / "X or more" / "at least X" | free |
| "more than X" | charged |
| "within X" | charged (strictly under X), unless the text pairs it with "more than X" |

**Why.** Every policy puts a boundary somewhere, and consistency is what makes
the answer defensible. The last row matters: `SUP-404` (Lufthansa) says "Fully
refundable if cancelled **more than** 24 hours before… **Within** 24 hours: EUR
120", which puts exactly 24.0 hours on the charged side — the opposite of
`SUP-201`'s "at least 24 hours before", where 24.0 is free.

**Evidence.** Encoded per-window in `config/policies.yaml` as
`min_inclusive` / `max_inclusive`, and asserted exhaustively in
`tests/test_boundaries.py`. Worked example 3 confirms the inclusive reading of
`SUP-102`'s middle band: at 4 days the 50% band applied, and the text is
"between 7 and 3 days".

---

## A-17 — Day-based policies count calendar days in the service city

**Rule.** `days_before` is the difference between the service **date** and the
request date re-expressed in the service city's time zone. `hours_before` is
elapsed real time in UTC. Hour-based policies use hours; day-based policies use
days.

**Why.** "3 days before check-in" is a date difference a hotel reads off a
calendar, not a 72-hour stopwatch. Using hours for a day-based policy, or the
customer's own date for a foreign service, both produce wrong charges.

**Evidence.** `SUP-303` (Bali Island Drivers) is the clean case: a transfer at
09:00 on the 5th, cancelled at 23:30 local on the 4th, is one calendar day
before and therefore free, with under ten hours of real time remaining. Half an
hour later — 00:30 on the 5th — it is same-day and charged in full. Both are
asserted in `tests/test_boundaries.py`.

---

## A-18 — A flight is timed from its departure city

**Rule.** A flight component's clock is the time zone of its `city`, which the
data populates with the departure city.

**Why.** A departure deadline is counted against the departure airport's clock.

**Evidence.** `PYT-26106-C09` is "Flight Amsterdam to Mumbai" with
`city = Amsterdam`; `PYT-26102-C07` is "Flight Denpasar to Mumbai" with
`city = Denpasar`. The pattern holds across all 100 flight rows.

---

# Data findings

Everything the data said that the brief did not, with row IDs.

### 1. Time zones change the answer — CR-9020

`PYT-26117-C07`, the Phi Phi boat tour, starts 2026-12-19 11:00 in Phuket
(UTC+7). The request is 2026-12-18 10:30 IST (UTC+5:30). Wall-clock subtraction
gives 24.5 hours and a free cancellation. In UTC it is **exactly 23 hours**, so
`SUP-201`'s 24-hour deadline has passed and the full ₹13,790 is charged. The
1½-hour offset between IST and ICT is the entire difference.

### 2. A duplicate request — CR-9004 / CR-9005

Both cancel all of `PYT-26122`, seven minutes apart (18:02 and 18:09 on 4
December), with the identical reason "Personal reasons." Treated as a
double-submit: CR-9004 settles, CR-9005 is `DUPLICATE`.

### 3. A trip that had already started — CR-9010

`PYT-26107` departed 2026-12-05; the request ("Death in the family. Need to fly
back immediately.") arrived 2026-12-08 10:00 IST. Five components are already
used (`C01`–`C04`, and the insurance `C09`). `C05`, a transfer, is still 30
minutes away and is charged `SUP-301`'s THB 1,500 fee. CR-9020 (`PYT-26117`,
departed 15 December) is the same shape.

### 4. A supplier with no policy at all — SUP-299

Krabi Kayak Adventures appears on `PYT-26133-C07` (₹11,470) but has no entry in
`supplier_policies.md`. Encoded explicitly as `confidence: MISSING` with an
`UNKNOWN` window. CR-9014's charge is therefore undetermined and ranges
₹62,620–₹74,090.

### 5. A policy with a deadline but no amount — SUP-109

Alpine Lodge Interlaken: "Cancellation charges apply within 7 days of arrival."
A boundary with no rate. Outside 7 days we can safely read "no charge applies";
inside, the amount is unknowable. Affects CR-9007 (`PYT-26129-C06`, 6 days out,
₹91,290) and CR-9019 (`PYT-26142-C06`, 6 days out, ₹91,290). CR-9003's
Interlaken stay is 40 days out, so the same supplier is free and certain there.

### 6. A fee currency that is not the contract currency — SUP-403

Emirates: `supplier_currency` is **INR** on every row, but the policy text says
the fee is **USD 150 per passenger**. The fee currency comes from the policy
wording, not the contract. On `PYT-26111-C01` that is USD 300 → ₹27,300 at
90.9989. Reading the contract currency instead would have charged ₹300.

### 7. Two missing FX dates — 13 and 25 December 2026

All four currencies (EUR, SGD, THB, USD) are absent on both dates; the feed is
otherwise complete from 2026-11-01 to 2027-01-14. CR-9016 is dated 13 December
and falls back to the 12th, raising `FX_FALLBACK`.

### 8. A payment that arrived after the cancellation — CR-9001

`PAY-70064`, ₹1,05,150 on 2026-12-08, against a request dated 2026-12-01 10:05.
A week late. Counted (the money is ours to refund) and flagged. See A-13.

### 9. Worked example 4's negative refund — PYT-26115

The hand calculation produces **−₹694**. Not a transcription slip: 5% of the
₹13,870 that Universal Studios kept in full. It is the slab rule meeting a
fully non-refundable component. Handled by A-04, with the original behaviour
available behind a setting and both asserted in tests.

### 10. The fee slab is a cliff, not a taper

A cancelled value of ₹1,00,000 attracts a ₹5,000 fee; ₹1,00,001 attracts
₹3,000. One rupee more of cancelled value saves the customer ₹2,000. There is a
second cliff at ₹2,00,000 (₹6,000 → ₹2,000). No request in the pack lands near
either edge — the closest is CR-9014 at ₹1,96,120 — but it is worth knowing
before a customer finds it. `fee_slab_mode: banded` removes both cliffs.

### 11. The rounding mode is recoverable from the examples

Example 5: 5% of ₹39,850 = ₹1,992.50, recorded as **₹1,992** (down).
Example 4: 5% of ₹13,870 = ₹693.50, recorded as **₹694** (up).
Half-up gives 1,993; half-down gives 693. Only `ROUND_HALF_EVEN` gives both.
This was derived from the data rather than assumed, and it is asserted directly
in `tests/test_money.py`.

### 12. Unused insurance in cases that look claimable

Five requests give a medical or bereavement reason on a booking that includes a
`SUP-601` TravelSure policy: CR-9010, CR-9018, CR-9019, CR-9020, CR-9021. The
premium is non-refundable, so the customer pays for the policy either way — they
may as well claim on it. Raised as `INSURANCE_CLAIM_POSSIBLE` and as a goodwill
suggestion. Note `PYT-26131` (CR-9008, "Medical emergency") has **no** insurance
line, so no pointer is offered there.

### 13. Eight bookings are part-paid

`PYT-26116`, `-26125`, `-26127`, `-26129`, `-26131`, `-26135`, `-26138`,
`-26143` have paid only their first instalment. Three of them cancel, and all
three produce a balance due rather than a refund: CR-9007, CR-9011, CR-9018.
See A-14.

### 14. Things the data got right, which are worth stating

Checked at load time, and all clean:

- component `sell_price_inr` sums to `total_value_inr` for all 50 bookings
- the "(N pax)" in every component description matches `bookings.travellers`,
  so `PAX_MISMATCH` never fires on this pack — the check is there for the next
  one
- every `supplier_id` in `components.csv` has a policy entry (31 of them)
- every city in `components.csv` has a time zone
- every component named by a request belongs to that request's booking
- every currency in use has FX data
