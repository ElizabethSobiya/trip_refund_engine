# Data directory

This directory is intentionally empty in version control. The Pickyourtrail
data pack is confidential and is not published.

To run the engine, the tests or the app, copy the eight files from
`PYT_FDE_data_pack.zip` into this directory:

```
data/bookings.csv
data/components.csv
data/payments.csv
data/fx_rates.csv
data/cancellation_requests.csv
data/supplier_policies.md
data/pyt_cancellation_policy.md
data/worked_examples.md
```

`pytest` and `run_all.py` both read from here and will fail with a clear
`FileNotFoundError` naming the missing file until the pack is in place.

Three more files are missing from this repository for the same reason, and the
private bundle carries all three:

```
config/policies.yaml
ASSUMPTIONS.md
APPROACH.md
```

`config/policies.yaml` encodes no customer rows, only the supplier
cancellation terms, but each window carries the supplier's clause verbatim, so
it reproduces most of `supplier_policies.md` and belongs with the pack rather
than in public. Copy it into `config/` beside `settings.yaml`. The two
markdown files go in the repository root.
