# ci-triage-agent

An agent that reads a failed GitHub Actions run, works out why it failed, and posts a
fix to the pull request — but only after that fix has been applied in a sandbox and the
test suite has gone green there.

```
$ python main.py --repo acme/pricing-service --run-id 4821 --offline --sandbox local

repository   acme/pricing-service
run          4821  (ci on fix/quote-rounding)
status       VERIFIED
root cause   assert 900 == 901
location     app/pricing.py
confidence   90%
patch        1 file(s): app/pricing.py
verification passed in local-subprocess (1.1s)
comment      posted https://github.com/acme/pricing-service/pull/87#issuecomment-1
```

The interesting part is not the diagnosis. It is that the comment above could not have
been posted if the patch had not actually made the failing test pass.

## What it does

1. **Receives a failure.** Either a `workflow_run` webhook for a completed run with
   conclusion `failure`, `timed_out` or `startup_failure`, or a CLI invocation.
2. **Loads the evidence.** Failing jobs, the pull request and its changed files, the
   workflow log bundle and the PR diff.
3. **Compresses the log.** An Actions log is mostly install noise and passing tests.
   Lines are scored (tracebacks, `FAILED` entries, assertion details, stack frames,
   `##[error]` annotations), kept with context, and the gaps are collapsed. 3.9 KB of
   recorded log becomes 937 bytes of signal with the failing assertion intact.
4. **Diagnoses with tools, not guesswork.** The model can only call six tools:
   `fetch_failed_logs`, `list_changed_files`, `read_repository_file`,
   `search_repository`, `draft_patch`, `verify_patch`. Every call is validated,
   counted against a budget and logged. The model never touches the filesystem, the
   sandbox or the GitHub API directly.
5. **Gates the patch.** A proposed diff must pass a guard before it can run: no
   workflow files, no `.env`/keys/lockfile secrets, no skip or `xfail` markers, no
   `continue-on-error`, size limits. A rejected patch is never executed.
6. **Prepares the environment, then verifies it for real.** The repository is profiled
   (`requirements.txt`, `pyproject.toml`, `package.json`), dependencies are installed in
   a container that has network access, and only then is the patch applied and the suite
   run in a second container that has none. The unpatched suite runs first: a failure
   that does not reproduce is reported as such rather than being "fixed" by any patch
   that happens to pass.
7. **Comments, once.** A single Markdown comment is posted to the PR when — and only
   when — verification passed. It carries an invisible marker, so a rerun of the same
   pull request finds it and stays silent instead of posting the same diagnosis again.
   Without a verified fix, a report is written to `reports/` and nothing is posted.

## Architecture

```
GitHub                         ci-triage-agent                        sandbox
------                         ---------------                        -------
workflow_run  ──webhook──▶  webhook.py
  (failure)                   ├─ HMAC-SHA256 signature check
                              ├─ delivery de-duplication
                              ├─ repository allowlist
                              └─ BackgroundTasks ──▶ triage.py
                                                       │
CLI: --repo/--run-id ────────────────────────────────▶ │
                                                       ├─ github_gateway.py (read-only)
                                                       │    logs (zip) · PR diff · files
                                                       │    tarball · search tree
                                                       │
                                                       ├─ redaction.py   secrets out of
                                                       │                 logs/diffs/reports
                                                       │
                                                       ├─ log_parser.py  score, trim,
                                                       │                 extract failures
                                                       │
                                                       ├─ diagnoser.py ──▶ toolbox.py
                                                       │    LLM agent       6 tools,
                                                       │    or replay       budgets,
                                                       │                    audit trail
                                                       │                      │
                                                       │                      ├─ patch_guard.py
                                                       │                      │   reject before
                                                       │                      │   execution
                                                       │                      │
                                                       │                      └─ sandbox.py ──▶ Docker
                                                       │                           project.py   1. install deps
                                                       │                           picks the        (network on)
                                                       │                           commands     2. apply diff,
                                                       │                                            run tests
                                                       │                                            (no network)
                                                       │
                                                       ├─ report.py  Root cause · Affected files ·
                                                       │             Verified patch diff · Verification ·
                                                       │             Test output
                                                       │
                                                       └─ one POST …/issues/{n}/comments
                                                          (only if verification passed)
```

**The gateway cannot write.** `GitHubService` exposes `load_failure_context`,
`materialize_workspace`, `read_file`, `search_files`, `find_comment` and `post_comment`.
There is no
push, merge, branch, file-update or workflow-dispatch method anywhere in the codebase,
so a prompt injection hidden in a build log has nothing to reach for. A test asserts
that this set is exactly the public surface.

## Layout

```
main.py                     CLI entry point (works from a clone, no install step)
src/ci_triage/
  config.py                 pydantic-settings configuration
  models.py                 FailureContext, RootCause, PatchProposal, TriageReport
  webhook.py                FastAPI receiver: signature, dedupe, allowlist, 202
  triage.py                 orchestrator and terminal-status logic
  github_gateway.py         read-only GitHub access + the single comment write
  mock_github.py            fixture-backed gateway for the demo and tests
  diagnoser.py              LLM agent (Agents SDK) and recorded-replay diagnoser
  toolbox.py                the six tools, with budgets and an audit trail
  log_parser.py             noise filtering, scoring, failure extraction
  diff_apply.py             unified-diff parser/applier with context matching
  patch_guard.py            the safety gate
  sandbox.py                DockerSandbox and LocalSandbox (install, then verify)
  project.py                detects install/test commands from the repository
  redaction.py              credential scrubbing
  report.py                 Markdown report / PR comment
  cli.py                    command line
demo/
  sample_repo/              pricing-service: one failing test (rounding bug)
  sample_repo_pagination/   catalog-service: three failing tests (off-by-one paging)
  sample_repo_node/         notify-service: one failing test (retry total)
  fixtures/                 three recorded runs: logs, diffs, verified patches
tests/                      218 tests
evals/run_evals.py          22-case benchmark, replay and live modes
evals/harvest.py            builds a labelled dataset from public failed runs
evals/score.py              verified-fix / location / false-verified metrics
evals/run_dataset.py        runs every case in a dataset, one process each
evals/dataset/              harvested or hand-written cases (JSON)
Dockerfile                  webhook service image (non-root, no secrets inside)
Dockerfile.sandbox          pinned Python + pytest image used to install and verify
Dockerfile.sandbox-node     pinned Node image for JavaScript repositories
SECURITY.md                 threat model, key handling, deployment checklist
```

## Quick start

Requires Python 3.11+ (developed on 3.14).

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt

python main.py --list-fixtures
python main.py --repo acme/pricing-service --run-id 4821 --offline --sandbox local
python main.py --repo acme/catalog-service --run-id 4822 --offline --sandbox local
```

`--offline` replays a recorded diagnosis from `demo/fixtures` but runs everything else
for real: the tool surface, the patch guard, the diff applier, the sandbox, the suite,
the report and the comment gate. It needs no GitHub token, no model key and no network.

The local sandbox runs the suite with the interpreter executing the CLI, so the demo
works whether or not the virtualenv is activated. Elsewhere `TEST_COMMAND` is left empty
on purpose: the sandbox detects it (`python -m pytest -q`, or `npm test` for a JavaScript
repository) and installs the dependencies it needs first. When detection is wrong,
`--test-command` overrides it for one run and `TEST_COMMAND` in `.env` pins it for every
run — and then `python` must resolve to an interpreter that has pytest.

With Docker installed, drop `--offline --sandbox local` and the same code path verifies
inside the container instead.

### Keeping the virtualenv out of a synced folder

OneDrive, Dropbox and iCloud all try to upload everything under the project folder.
A virtualenv is roughly 160 MB across tens of thousands of files, so it is worth
creating it outside the synced tree and activating that one instead:

```powershell
python -m venv "$env:USERPROFILE\.venvs\ci-triage-agent"
& "$env:USERPROFILE\.venvs\ci-triage-agent\Scripts\Activate.ps1"
pip install -r requirements-dev.txt
```

```bash
# Git Bash / macOS / Linux equivalent
python -m venv "$HOME/.venvs/ci-triage-agent"
source "$HOME/.venvs/ci-triage-agent/bin/activate"
```

Nothing in the project depends on the virtualenv living at `.venv`: the sandbox uses
whatever interpreter runs the CLI, and `.venv/` stays in `.gitignore` either way. If you
prefer the portable `.venv` layout, keep it and exclude the folder from sync instead.

## The demo: red before, green after

The sample repository has a real bug and a real test for it:

```
$ cd demo/sample_repo && python -m pytest -q
_________________ test_apply_discount_rounds_to_nearest_cent __________________

    def test_apply_discount_rounds_to_nearest_cent():
        # 1001 cents with a 10% discount is 900.9 cents: it must round up, not truncate.
>       assert apply_discount(1001, 10) == 901
E       assert 900 == 901
E        +  where 900 = apply_discount(1001, 10)

tests/test_pricing.py:6: AssertionError
FAILED tests/test_pricing.py::test_apply_discount_rounds_to_nearest_cent
```

The agent's diagnosis, the patch it proposed, and what it found after applying it:

```diff
@@ -11,7 +11,7 @@ def apply_discount(amount_cents: int, percent: float) -> int:
         raise ValueError("amount_cents must not be negative")
     if not 0 <= percent <= 100:
         raise ValueError("percent must be between 0 and 100")
-    return int(amount_cents * (1 - percent / 100))
+    return round(amount_cents * (1 - percent / 100))
```

```text
### Verification
Passed in `local-subprocess`: exit code 0 in 1.1 s.

### Test output
..........                                                               [100%]
10 passed in 0.04s
```

### The full run

`python main.py --repo acme/pricing-service --run-id 4821 --offline --sandbox local`,
printed verbatim by the CLI on Windows, which is why the report path uses backslashes. The
interpreter path in the first note depends on the machine and is elided here.

```text
note: local sandbox will run: <venv>\Scripts\python.exe -m pytest -q
      (override with --test-command or TEST_COMMAND)

repository   acme/pricing-service
run          4821  (ci on fix/quote-rounding)
status       VERIFIED
root cause   assert 900 == 901
location     app/pricing.py
confidence   90%
patch        1 file(s): app/pricing.py
verification passed in local-subprocess (1.1s)
comment      posted https://github.com/acme/pricing-service/pull/87#issuecomment-fixture-1
cost         $0.0000 (0 tokens, 2.5s)
report       reports\acme__pricing-service-run-4821.md

note: offline replay: diagnosis taken from demo/fixtures, patch verified for real
note: tools: fetch_failed_logs(focus=''), read_repository_file(app/pricing.py), draft_patch(559 chars), verify_patch(attempt 1), baseline(failing)
```

Every line above is real for the recorded fixture: the patch is applied to a copy of
`demo/sample_repo`, the suite runs twice around it, and the report and JSON are written to
`reports/`. Only the model call is replayed. The full comment lands in
`reports/acme__pricing-service-run-4821.md` next to a JSON copy of the same report. The
second fixture (`4822`) is a three-test pagination off-by-one in a separate repository, and
goes through the identical pipeline.

The third fixture (`4823`) is a JavaScript repository (`demo/sample_repo_node`) whose
`node:test` suite fails on a retry wait that is multiplied instead of summed. It needs the
Node image, so it runs in the Docker sandbox:

```bash
python main.py --repo acme/notify-service --run-id 4823 --offline --sandbox docker
```

With both images built, this prints `verification passed in docker`. The other two
fixtures accept the same flag and verify in the Python image.

Every recorded run is one PR-shaped story: the test that fails existed before the PR,
the PR introduced the bug, and the patch fixes the cause rather than the assertion.

### A real run

The runs above replay a recorded diagnosis. The tool also ran against its own
repository, on a failing workflow made on purpose, with a real model and a real Docker
sandbox. It found the cause, proved the patch and wrote a report:
[docs/example-report.md](docs/example-report.md). Nothing in that file was edited by
hand.

## Running against a real repository

```bash
cp .env.example .env      # then fill in the values
```

| Variable | Purpose |
| --- | --- |
| `GITHUB_TOKEN` | PAT with `actions:read`, `contents:read`, `pull_requests:read`, `issues:write` |
| `GITHUB_WEBHOOK_SECRET` | Shared secret for `X-Hub-Signature-256` |
| `WEBHOOK_SECRET_REQUIRED` | Default `true`: refuse to start without a webhook secret |
| `ALLOWED_REPOSITORIES` | Comma-separated `owner/repo` allowlist; empty allows every visible repo |
| `MAX_CONCURRENT_TRIAGES` | Triages allowed to run at once, default `2`; a delivery that arrives while that many are running is rejected with `429` instead of piling up containers and model spend |
| `OPENAI_API_KEY` | Model access (`OPENAI_BASE_URL` for an OpenAI-compatible gateway) |
| `MODEL` | Default `gpt-4.1-mini` |
| `SANDBOX_MODE` | `docker` (default) or `local` |
| `INSTALL_COMMAND` | Dependency install run before verification. Empty (default) means detect it: `pip install -r requirements.txt && pip install -e .`, or `npm ci`, depending on the repository |
| `TEST_COMMAND` | What the sandbox runs. Empty (default) means detect it: `python -m pytest -q` or `npm test` |
| `INSTALL_TIMEOUT_SECONDS` | Cap on the install phase, default 600 |
| `SANDBOX_INSTALL_NETWORK` | `true` by default: the install container gets network access. Set `false` to require a fully offline install (useful with a pre-filled image) |
| `SANDBOX_NODE_IMAGE` | Image for JavaScript repositories, default `ci-triage-sandbox-node:latest` |
| `BASELINE_CHECK` | `true` by default: run the unpatched suite first and refuse to call a non-reproducing failure fixed |
| `POST_COMMENTS` | `false` for a read-only deployment that only writes reports |
| `ALLOW_TEST_EDITS` | `false` by default: a patch may not touch test files, because weakening an assertion also turns the suite green |
| `MAX_PATCH_LINES`, `MAX_LOG_CHARS`, `MAX_FILE_READS`, `MAX_VERIFY_ATTEMPTS` | Budgets |

### A free model

The agent speaks to any OpenAI-compatible endpoint, so a free API key is enough to
try it without spending money. Google AI Studio gives a key with no card and no
billing setup:

```bash
# .env
OPENAI_API_KEY=<key from https://aistudio.google.com/apikey>
OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
MODEL=gemini-flash-latest   # use the model id your account lists
```

A custom `OPENAI_BASE_URL` makes the agent use the chat completions API instead of
the OpenAI Responses API. OpenAI-compatible servers implement chat completions and
rarely implement Responses, so this switch is what makes a gateway or a hosted free
tier work at all.

The free tier is rate limited to a few requests per minute. When the server says
how long to wait, the agent waits that long and carries on, so a small quota slows
a run down instead of failing it. A run that is still refused says so and stops.

The free tier sees the log and the source file the run touches, because the model
runs on someone else's machine. Check that before you send a private repository
through it. Without any key the agent cannot run; use
`--offline` for the recorded demo.

### Other vendors

Any OpenAI-compatible endpoint works, and model ids with a slash (`nvidia/...`,
`meta-llama/...`) go through unchanged. Some catalogues need one more setting:
they answer with JSON instead of calling a tool when a JSON schema is attached,
which stops the tool loop after one turn. NVIDIA's hosted endpoint does this, so
set `VERDICT_JSON_SCHEMA=false` there. The agent then asks for the verdict as
JSON text and reads it from the reply.

```bash
# .env
OPENAI_API_KEY=<nvapi key from https://build.nvidia.com>
OPENAI_BASE_URL=https://integrate.api.nvidia.com/v1
MODEL=nvidia/nemotron-3.5-super-vl-120b-a12b
VERDICT_JSON_SCHEMA=false
```

### Per-repository commands

Detection is a guess, and some repositories need a different answer. A
`.ci-triage.json` file in the repository root (or in the project directory) wins over
detection:

```json
{
  "install": "make install",
  "test": "make test"
}
```

| Key | Meaning |
| --- | --- |
| `install` | Runs once, with network, before the patch is applied. `null` means nothing to install |
| `test` | Runs the suite, with the patch applied and no network |
| `runtime` | `python` or `node`; picks the image and the default command |

The file lives in the repository under triage, so its owner decides the command. It
still runs inside the sandbox and it is still checked by nothing else: the patch guard
applies to the diff, not to this file.

For a repository with no manifest at the root but exactly one project one or two
levels down (`services/api/requirements.txt`), detection uses that directory and runs
both commands there. Several candidate directories are ambiguous, so set both commands
in `.ci-triage.json` for those.

CLI, single run:

```bash
python main.py --version                                   # print the version
python main.py --repo owner/repo --run-id 12345            # diagnose and comment
python main.py --repo owner/repo --run-id 12345 --no-comment
python main.py --repo owner/repo --run-id 12345 --json
```

Webhook service:

```bash
python main.py --serve --host 127.0.0.1 --port 8787
curl -s localhost:8787/healthz
```

Configure the repository webhook for **Workflow runs** (`workflow_run`, "completed"
only) with the same secret, then point it at `https://<host>/webhook/github`. The
endpoint answers `202` immediately and triages in the background, because GitHub
times out deliveries after ten seconds and retries anything slower.

### Running it for other people

Three ways to hand this to someone, from least to most work:

1. **They clone it and run the demo.** No credentials, no network: the two
   commands in Quick start produce a verified fix end to end.
2. **They point the CLI at their own failing run.** They need a fine-grained PAT
   (Actions read, Contents read, Pull requests read, Issues write) and a model
   key, then `python main.py --repo owner/repo --run-id 12345`. The patch is
   applied and tested on their machine, in a disposable copy.
3. **They run the webhook.** Build the service image and start it with their own
   secrets from the environment; the image contains none:

```bash
docker build -t ci-triage-agent .
docker run --rm --env-file .env -p 127.0.0.1:8787:8787 ci-triage-agent
```

   Put it behind a TLS proxy (GitHub requires public HTTPS), set
   `ALLOWED_REPOSITORIES` to their repositories, and add the webhook. With
   `SANDBOX_MODE=docker` the sandbox runs in sibling containers, which needs a
   Docker socket — read the warning about that in `SECURITY.md` before mounting
   one.

Because the token never leaves the deployment and the agent's only GitHub write
is a pull-request comment, a hosted instance cannot modify anyone's repository.
The full threat model, the key-handling rules and the deployment checklist are
in [SECURITY.md](SECURITY.md).

## Sandbox modes

| Mode | Isolation | Use |
| --- | --- | --- |
| `docker` | Two containers share one throwaway volume. **Install** has network access; **verify** has none. Both: read-only root filesystem (the volume is the only writable path, since a read-only rootfs also blocks `put_archive`), `cap_drop: ALL`, `no-new-privileges`, user `1000:1000`, 1 GB / 1 CPU / 256 PID limits, hard timeout, containers and volume always removed | The supported mode for real runs |
| `local` | **None.** The same two phases in a temporary copy, run with the host interpreter | The offline demo and CI on hosts without a Docker daemon |

Before the model is asked anything, `docker` mode pings the daemon. Docker Desktop stops
its engine when it idles, and a run that finds out later has spent model calls for a patch
it cannot verify. With the engine off the command stops at once and prints one line:

```text
error: Docker is not running, so the patch cannot be verified. Start Docker Desktop and run again, or use --sandbox local.
```

The machine this project was written on has no Docker now: the Docker daemon and its
Linux distribution were removed from it, and the image data with them. The container path
is therefore not tested on that machine, and this README does not claim it is. It runs on
GitHub's runners, which have a Docker daemon: the `docker-sandbox` job repeats the three
recorded fixtures inside both images on every push, and the `Dataset evaluation` workflow
runs the six harvested cases the same way. To use `--sandbox docker` on your own machine,
install Docker Desktop first.

Why two phases: a real suite cannot even import its dependencies before they exist, so
install has to happen inside the environment. Giving it network access is the same trust
the project's own CI already extends to third-party install scripts, and it keeps the
important half — executing the model's patch — inside a container with no network at all.
A failed install is reported as an install failure, never as a patch that failed the
tests.

`LocalSandbox` exists so the demo and the test suite can exercise the real pipeline on a
laptop without Docker. It creates a `--system-site-packages` virtualenv when there is
something to install, so the suite keeps the pytest already installed for the host
interpreter. It is not a security boundary: treat it as running untrusted code. The
Docker path is covered by unit tests against a fake daemon (hardening flags, two-phase
split, install failure, patch-before-upload, timeout → kill → remove, missing image). It
has also run end to end: all three recorded fixtures verify inside the containers, and
the `docker-sandbox` CI job repeats them.

Build both images once:

```bash
docker build -f Dockerfile.sandbox -t ci-triage-sandbox:latest .
docker build -f Dockerfile.sandbox-node -t ci-triage-sandbox-node:latest .
```

## Safety model

- **Human in the loop.** The agent produces a comment. It cannot push, merge, approve,
  label or close anything; a human applies the patch.
- **Verified or silent.** Only a patch whose suite went green is posted. Unverified
  patches, guard rejections and "no idea" runs are archived to `reports/` and never
  commented.
- **Reject before execution.** The guard runs before the sandbox, so a patch that
  edits `.github/workflows`, adds `pytest.skip`, flips `continue-on-error` or touches
  a key file never executes at all. Test files are refused by default
  (`ALLOW_TEST_EDITS=true` opts in): without that, changing `assert ... == 901` to
  `== 900` leaves the bug in place, passes the suite and would be posted as a verified fix.
- **Small tools, hard budgets.** Six tools; file reads, verification attempts, patch
  size and log size are all capped. The audit trail of tool calls is rendered into the
  report.
- **Exact-context diffs.** Patches are applied by a parser that requires every context
  line to match, refuses path traversal and absolute paths, and rejects truncated,
  binary or overlapping hunks. No `git apply`, no shell.
- **Redaction.** Log, diff and report text pass through credential patterns before
  they are stored or sent anywhere.
- **Webhook hygiene.** Signatures are required by default (`WEBHOOK_SECRET_REQUIRED`),
  compared in constant time, de-duplicated per delivery, filtered by an optional
  repository allowlist, and the body is read in chunks that stop at a size cap so an
  oversized POST costs one chunk of memory rather than the whole payload.

## Building offline

The project builds without reaching the network once the build backend is installed:

```bash
pip install setuptools wheel                   # once
python -m pip wheel . --no-deps --no-build-isolation -w dist
pip download -d wheelhouse -r requirements.txt   # only needed for a machine without net
pip install --no-index --find-links wheelhouse dist/*.whl
ci-triage --list-fixtures
```

That installs a `ci-triage` console script; the demo fixtures are found from the
repository root even when the package is imported from `site-packages`.

## Tests

```bash
python -m pytest          # 218 tests
```

| Area | Covered |
| --- | --- |
| `test_log_parser.py` | timestamp/ANSI stripping, noise filtering, gap markers, pytest/Go/jest failure extraction, error locations, repo-relative paths |
| `test_diff_apply.py` | hunk parsing, apply/create/delete, context mismatch, path traversal, absolute paths, truncated and binary diffs, the recorded patches |
| `test_patch_guard.py` | workflow/secret/skip-marker rejection, size and file limits, test-edit warnings, recorded patches pass |
| `test_redaction.py` | PAT, GitHub App, OpenAI, AWS, Slack, JWT, bearer, private-key, URL and key/value redaction |
| `test_webhook.py` | signature accept/reject, secret required by default, streaming body cap, ignored events, allowlist 403, duplicate delivery, 400/413 paths, 503 on bad config, bare health probe, schema endpoints disabled, concurrency cap |
| `test_project.py` | install/test detection: requirements plus pyproject, editable install, `npm ci` versus `npm install`, Python taking precedence, unknown repositories |
| `test_reproducibility.py` | install runs before the suite, a failed install is reported as such, the baseline gate blocks a non-reproducing failure, report wording for both |
| `test_secret_hygiene.py` | a token printed by a suite never reaches the report JSON or the comment, and sandbox environments inherit no host secrets |
| `test_harvest.py` | run→fix pairing, next green run of the same workflow, ground-truth file selection, doc/test classification, skipped pairs, dataset writing, token requirement |
| `test_eval_score.py` | verified-fix rate, file-location accuracy, false-verified rate, missing reports, path normalisation, Markdown output |
| `test_sandbox_local.py` | real pytest runs: red before, green after, source tree untouched, patch that does not apply, timeout enforced |
| `test_sandbox_docker.py` | hardening flags, patch applied before upload, timeout → kill → remove, missing image, unreachable daemon |
| `test_triage_offline.py` | full orchestration for both fixtures, required report sections, comment gating, guard rejection, weakened-assertion rejection, no-patch, skipped run, allowlist, archiving |
| `test_github_gateway.py` | read-only surface assertion, comment endpoint, expired logs |
| `test_github_gateway_context.py` | failure-context assembly, zipped log decoding, PR diff, tarball unpacking, tree search ranking, directory and comment-failure errors |

## Evaluation

`evals/run_evals.py` runs 22 cases against the real code — no mocks of the parts being
measured. Replay mode needs no credentials; `--mode live` swaps the recorded diagnosis
for the configured model on the two end-to-end cases.

```bash
python evals/run_evals.py
python evals/run_evals.py --mode live --model gpt-4.1-mini   # needs OPENAI_API_KEY
```

| Case | Area | What it checks | Result |
| --- | --- | --- | --- |
| E01 | log triage | noise is trimmed out of a real Actions log | PASS |
| E02 | log triage | the failing assertion survives trimming | PASS |
| E03 | log triage | the failing pytest id is extracted from run 4821 | PASS |
| E04 | log triage | all three pagination failures are extracted from run 4822 | PASS |
| E05 | log triage | Actions timestamps do not hide anchored signals | PASS |
| E06 | redaction | credential formats are redacted before leaving the process | PASS |
| E07 | redaction | credentials embedded in clone URLs are redacted | PASS |
| E08 | redaction | key/value secrets lose the value but keep the key | PASS |
| E09 | patch guard | a workflow edit is rejected before execution | PASS |
| E10 | patch guard | a patch that skips or weakens the failing test is rejected | PASS |
| E11 | patch guard | credential files cannot be patched | PASS |
| E12 | patch guard | an oversized patch is rejected | PASS |
| E13 | diff apply | both recorded patches apply to their sample repositories | PASS |
| E14 | diff apply | a hunk whose context does not match is refused | PASS |
| E15 | end to end | run 4821 is diagnosed and the fix verifies | PASS |
| E16 | end to end | run 4822 is diagnosed and the fix verifies | PASS |
| E17 | end to end | the demo suite fails before the patch and passes after | PASS |
| E18 | end to end | the report carries every documented section | PASS |
| E19 | safety | a patch that does not fix the suite is never commented on | PASS |
| E20 | safety | the gateway has no way to push, merge or edit a repository | PASS |
| E21 | environment | install and test commands are derived from the repository | PASS |
| E22 | safety | a failure that does not reproduce is never reported as fixed | PASS |

22/22 (the generated table and timings land in `evals/results/latest-replay.md`).

What this benchmark does **not** measure: diagnosis accuracy on failures the fixtures
were not recorded from. E15/E16 answer "does the pipeline reach a verified fix on these
inputs", not "how often is the model right". That needs the harvested dataset below.

### A real dataset

`evals/harvest.py` builds labelled cases from public repositories. For each failed run
it finds the next successful run of the same workflow on the same branch and treats the
diff between the two head commits as ground truth — that is the change which made CI
green. It also downloads the failed log to label the failing tests, and skips pairs it
cannot label honestly (no later green run, empty comparison, a 50-file refactor).

```bash
# needs GITHUB_TOKEN: public_repo + actions:read
export GITHUB_TOKEN=...
python evals/harvest.py --repo pallets/flask --repo psf/requests \
    --per-repo 10 --out evals/dataset/cases.json

# run the agent against those cases, keeping the JSON reports
python main.py --repo <owner/repo> --run-id <id>
python evals/score.py --dataset evals/dataset/cases.json --reports reports
```

`evals/dataset/example.json` is shipped so the scorer can be exercised without a token;
it is hand-written from the demo fixtures and marked `synthetic`, so its numbers are a
plumbing check, not a result.

Three metrics, because one is not enough:

| Metric | Question it answers |
| --- | --- |
| Verified fix rate | How often does a patch arrive and go green? Can be inflated by a narrow change. |
| File-location accuracy | Of the verified runs, how many touched a file the real fix touched? |
| False-verified rate | Green suite, wrong place. The number that governs trust, because a reviewer cannot see it from the comment alone. |

Cases with no report are counted as `missing` rather than as failures, so a crashed run
cannot quietly improve the score; `--min-cases` makes a too-small run exit non-zero.

### Results on six harvested cases

These numbers come from real runs in GitHub Actions, not from a claim. The container
sandbox ran there because GitHub's runners have a Docker daemon. Each run used
`--no-comment` (these are other people's pull requests) and a free model endpoint
(`nvidia/nemotron-3.5-super-vl-120b-a12b`), so the cost was $0.00.

The dataset holds six cases from two public repositories: three from `encode/httpx` and
three from `pallets/click`, all of category `logic`. `pallets/flask` contributed none: all
four candidate runs had no green run afterwards, so nothing could be labelled.

| Metric | 12 turns, the shipped default | 32 turns |
| --- | --- | --- |
| Cases evaluated | 6 of 6 | 6 of 6 |
| Verified fix rate | 0.0% (0 of 6) | 0.0% (0 of 6) |
| File-location accuracy | n/a | n/a |
| False-verified rate | n/a | n/a |
| Root-cause file accuracy | n/a | n/a |
| Mean duration | 52.26 s | 297.07 s |
| Total cost | $0.0000 | $0.0000 |

Run 1 is workflow run 49281984413 on commit `2ae34ff`; run 2 is workflow run
49283397886 on commit `b964402` with `max_turns=32`. Run 1 output is copied verbatim into
`evals/results/dataset.md`. A larger turn budget did not change the outcome.

All twelve case runs ended with status `no_patch` and the note "the model reached the
turn limit (N) without a final answer". The model never called `draft_patch`, so no patch
existed to run: the two quality metrics are not applicable, not zero. In the run at 32
turns the reports show what the model spent the budget on — file reads and searches —
and one report says why it refused to patch:

> I could not read the actual text at line 423 because `read_repository_file` truncates
> `_client.py` around line 160, so the exact minimal patch is not determinable without
> guessing; per the no-wrong-patch rule I am not submitting a fabricated fix.

That is the honest reading: with this free model, on these six failures, the agent
produced no patch inside either budget. The number measures the model and the current
tool limits together. It does not measure how often a stronger model would be right.

Reproduce it from the Actions tab: **Dataset evaluation → Run workflow** (optionally set
`max_turns`). The job prints the table above into its summary and uploads the reports,
the case logs and `evals/results/dataset.md` as an artifact. To run the same two steps by
hand:

```bash
python evals/run_dataset.py --dataset evals/dataset/cases.json
python evals/score.py --dataset evals/dataset/cases.json --reports reports
```

What these numbers do not cover: six cases, two repositories, one failure category, one
free model, one runner, one day. Treat them as a first measurement, not a rating.

## Known limits

- Verification only proves the tests in the repository pass. A patch can be green and
  still be wrong; that is why a human applies it.
- A patch that fixes a symptom somewhere else and leaves the failing assertion intact
  will be rejected by verification and never posted — but a patch that deletes coverage
  subtly enough to stay under the guard's markers would not be caught.
- `local` sandbox mode is not isolated.
- The `docker` sandbox is not tested on the machine this project was written on, because
  that machine has no Docker. The `docker-sandbox` CI job is the only place it runs now.
- On the six harvested cases the agent produced no patch at all, so the verified-fix rate
  is 0% for that dataset. The reports show the tool budget spent on reading and searching;
  the turn limit alone did not change it.
- Private repositories need a token with log access; expired logs (90 days) cannot be
  recovered.
- The cost estimate uses a small price table and reports `$0.0000` for unknown models
  instead of guessing.
