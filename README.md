# PYT cancellation refund tool

An internal tool for the Pickyourtrail support desk. An agent picks a
cancellation request and gets the refund figure, the reasoning behind every
rupee of it, and a message they can send the customer.

The number has to be right, and it has to be explainable to a customer who
asks "why only that much?". Everything below serves those two things.

---

## Setup

The data pack is confidential, and so is everything transcribed from it, so
neither is in this repository. The private bundle sent with the submission
carries the pieces this repository leaves out. See
[`data/README.md`](data/README.md) for where each one goes.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt && streamlit run app.py
```

Python 3.11 or newer. The app opens on <http://localhost:8501>.

### Run the tests

```bash
pytest                 # 435 tests, about 12 seconds
pytest -m "not slow"   # same thing; nothing is marked slow
pytest tests/test_worked_examples.py -v   # just the five hand-calculated cases
```

### Run the batch

```bash
python run_all.py                      # all 21 requests -> results/
python run_all.py --at "2026-12-19 10:00"   # pin the processing instant
python run_all.py --no-llm             # keyword reason classifier only
python run_all.py --quiet              # write the files, skip the table
```

Writes `results/results.csv` (one row per request) and `results/traces.json`
(the full reasoning per request), and prints a summary table, the needs-review
list, a flag tally and the queue totals. `results/` is gitignored because it is
derived from the confidential pack.

### Verify the engine independently

```bash
python tools/independent_check.py
```

Recomputes CR-9002, CR-9008 and CR-9017 from the raw CSVs with the supplier
policies transcribed by hand and **no imports from `engine/`**. It exits
non-zero on any mismatch. The same check runs inside `pytest`
(`tests/test_independent_check.py`) so it cannot rot.

---

## Where the settings live

All assumption switches are in [`config/settings.yaml`](config/settings.yaml),
one per behaviour, each commented with the assumption ID that documents it in `ASSUMPTIONS.md`,
which travels with the private bundle. The app's sidebar shows the active
values read-only and says where they live.

The ones most likely to be argued about:

| Setting | Default | What flipping it does |
|---|---|---|
| `charge_basis` | `sell_price` | Takes percentage charges on our cost price instead of what the customer paid |
| `cap_fee_at_refundable` | `true` | Off, the Pickyourtrail fee can push a customer into owing us money, which is what one of the hand-worked cases does |
| `fee_slab_mode` | `flat` | `banded` charges each slab on its own slice of value and removes the cliff at ₹1 lakh |
| `unknown_charge_settlement` | `conservative` | `optimistic` settles an undetermined charge at zero rather than at the full price |
| `cap_charge_at_sell_price` | `true` | Off, a supplier charge may exceed what the customer paid for that component |

The other config files:

- `config/policies.yaml`: every supplier policy as structured time windows.
  Each window carries the supplier's own clause, so this file quotes the
  confidential policy document throughout and is not in this repository. It
  comes with the private bundle. A test asserts each clause is a real
  substring of `data/supplier_policies.md`, so the registry cannot drift into
  paraphrase.
- [`config/timezones.yaml`](config/timezones.yaml): city to IANA zone.

---

## How it fits together

```
data/*.csv ──> loaders + validation ──> Snapshot ──┐
config/*.yaml ─────────────────────────────────────┤
                                                   ▼
                        engine.quote(request, snapshot, settings, prior_state)
                        validate → evaluate components → aggregate
                             → PYT fee → settle → status + flags + trace
                                                   │
                                   ┌───────────────┴───────────────┐
                                   ▼                               ▼
                        judgement (suggestions only)        app.py / run_all.py
```

| Module | Does |
|---|---|
| `engine/models.py` | Pydantic v2 models. `Decimal` money, floats rejected. `None` means "cannot determine", never zero |
| `engine/repository.py` | The data boundary, so CSV can be swapped for a DB or an API without touching the engine |
| `engine/loaders.py` | The only code that touches the filesystem |
| `engine/validation.py` | 7 error checks, 5 warning checks, run at load |
| `engine/timeutil.py` | The IST request clock against the service city's clock, compared in UTC |
| `engine/fx.py` | Rate on the request date, else the latest earlier rate, flagged |
| `engine/money.py` | `Decimal` from strings, `ROUND_HALF_EVEN` at three defined points |
| `engine/evaluator.py` | One component → one window → one charge |
| `engine/settlement.py` | Fee slabs, the fee cap, the retained-first ledger |
| `engine/quote.py` | The orchestrator, plus `quote_all` for the ordered replay |
| `judgement/` | Reason category, goodwill suggestions, customer message |
| `app.py` | The Streamlit UI |
| `run_all.py` | The batch |
| `tools/independent_check.py` | The cross-check that shares no code with the engine |

### The engine is pure

`quote()` reads no files, holds no global state and never calls
`datetime.now()`. The processing instant is passed in. That is what makes a
quote reproducible: the same inputs give the same number and the same trace
next March as today, which matters when a customer disputes a refund months
later.

### Three rules worth knowing before reading the code

**Unknown is not zero.** If a supplier never told us their cancellation terms,
their charge is `None` and the request goes to `NEEDS_REVIEW` with the range of
possible outcomes reported. It is never quietly treated as "they charge
nothing". `engine.money.total` returns `None` if any part is `None`, which is
what enforces this all the way up to the settlement.

**Hours and days are different measurements.** `hours_before` is elapsed real
time in UTC. `days_before` is a calendar date difference taken in the service
city, because "3 days before check-in" is something a hotel reads off a
calendar. One boat tour in the pack is 23 real hours away while the wall clock
suggests 24.5, and that flips a free cancellation into a 100% charge.

**Rounding is half-even, and that was derived, not chosen.** Two of the
hand-worked cases round a half-rupee fee in opposite directions. Half-up
explains one and not the other, half-down the reverse. Only `ROUND_HALF_EVEN`
explains both, so the data chose the mode rather than I did.

---

## Documentation

Both of these quote the data pack throughout, so they are not in this
repository and travel with the private bundle instead.

- `ASSUMPTIONS.md`: every assumption with its ID, the rule, why, the evidence,
  and the setting that controls it. Also the data findings list with row IDs.
- `APPROACH.md`: the approach note.

## What the engine will not do

- Quote a figure it cannot justify. An undetermined charge blocks `READY`.
- Chase a balance. Where a customer owes us money it is shown to the agent and
  left there.
- Apply a goodwill gesture on its own. Suggestions are sentences until a human
  accepts one, and an accepted waiver is labelled as a goodwill adjustment
  rather than replacing the policy figure.
- Waive a supplier's charge. That money has gone to a hotel in Phuket. Only
  Pickyourtrail's own fee is ours to waive.
- Send anything anywhere. The optional Anthropic calls receive the cancellation
  reason string, and nothing else. With no `ANTHROPIC_API_KEY` set, everything
  runs on keyword rules and a fixed template.
