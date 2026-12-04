> **Synthetic sample data.** Generated from `evals/dataset/example.json`, which is
> hand-written against the demo fixtures so the scorer can be exercised without a
> token. It is not a measurement of model accuracy on real failures.

## Dataset evaluation

- Dataset: `evals\dataset\example.json`
- Cases: 2 (2 evaluated, 0 missing)

| Metric | Value |
| --- | --- |
| Verified fix rate | 100.0% |
| File-location accuracy | 100.0% |
| False-verified rate | 0.0% |
| Root-cause file accuracy | 100.0% |
| Mean duration | 1.31 s |
| Total cost | $0.0000 |

| Category | Cases | Verified | Verified fix rate | Location accuracy | False-verified |
| --- | --- | --- | --- | --- | --- |
| logic | 2 | 2 | 100.0% | 100.0% | 0.0% |

| Case | Category | Status | Patch hit the fix | Duration |
| --- | --- | --- | --- | --- |
| acme__pricing-service-4821 | logic | verified | yes | 1.3s |
| acme__catalog-service-4822 | logic | verified | yes | 1.4s |
