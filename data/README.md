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

Nothing in `config/policies.yaml` is derived from customer rows - it encodes
only the supplier cancellation terms, each window carrying the clause it came
from - so the policy registry is safe to read without the pack.
