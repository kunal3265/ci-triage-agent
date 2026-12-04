## Evaluation results

- Mode: `replay`
- Cases: 22
- Passed: 22
- Failed: 0
- Skipped: 0
- Wall clock: 10.6s
- Python: 3.14.2 on win32

| Case | Area | What it checks | Result | Detail |
| --- | --- | --- | --- | --- |
| E01 | log triage | noise is trimmed out of a real Actions log | PASS | 3919 -> 937 chars |
| E02 | log triage | the failing assertion survives trimming | PASS | assertion and FAILED summary kept |
| E03 | log triage | the failing pytest id is extracted from run 4821 | PASS | tests/test_pricing.py::test_apply_discount_rounds_to_nearest_cent |
| E04 | log triage | all three pagination failures are extracted from run 4822 | PASS | 3 failing tests |
| E05 | log triage | Actions timestamps do not hide anchored signals | PASS | first signal: assert 900 == 901 |
| E06 | redaction | credential formats are redacted before leaving the process | PASS | 4 formats |
| E07 | redaction | credentials embedded in clone URLs are redacted | PASS | url userinfo removed |
| E08 | redaction | key/value secrets lose the value but keep the key | PASS | values replaced |
| E09 | patch guard | a workflow edit is rejected before execution | PASS | patch touches a protected path: .github/workflows/ci.yml |
| E10 | patch guard | a patch that skips or weakens the failing test is rejected | PASS | skip marker and weakened assertion both blocked |
| E11 | patch guard | credential files cannot be patched | PASS | .env, deploy/server.pem, secrets/access.key |
| E12 | patch guard | an oversized patch is rejected | PASS | patch changes 60 lines (limit 40) |
| E13 | diff apply | both recorded patches apply to their sample repositories | PASS | app/pricing.py, app/pagination.py |
| E14 | diff apply | a hunk whose context does not match is refused | PASS | rejected with a context mismatch |
| E21 | environment | install and test commands are derived from the repository | PASS | python and node profiles |
| E22 | safety | a failure that does not reproduce is never reported as fixed | PASS | green baseline blocked verification |
| E15 | end to end | run 4821 is diagnosed and the fix verifies | PASS | verified in 1.0s |
| E16 | end to end | run 4822 is diagnosed and the fix verifies | PASS | verified in 1.0s |
| E17 | end to end | the demo suite fails before the patch and passes after | PASS | 2 failing -> 0 failing |
| E18 | end to end | the report carries every documented section | PASS | 5 sections |
| E19 | safety | a patch that does not fix the suite is never commented on | PASS | unverified patch withheld |
| E20 | safety | the gateway has no way to push, merge or edit a repository | PASS | read-only surface, one comment |
