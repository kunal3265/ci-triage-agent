# pricing-service (sample)

The service the triage agent is demonstrated against. It is a plain standard
library package with a pytest suite, so the sandbox needs nothing beyond the
test runner.

Two defects are present on purpose, one per recorded run:

| Run | Defect | File |
| --- | --- | --- |
| 4821 | discount totals truncate instead of rounding | `app/pricing.py` |
| 4822 | page 1 reuses the second page's slice | `app/pagination.py` |

```bash
python -m pytest -q
```

The suite fails on a clean checkout; that is the point. The recorded logs in
`../fixtures` are the output of these runs.
