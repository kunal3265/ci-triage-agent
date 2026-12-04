#!/usr/bin/env python3
"""A 22-case benchmark for the triage pipeline.

Every case is a real assertion about this repository, not a mocked answer:

* log-triage cases run against the recorded Actions logs in ``demo/fixtures``,
* guard and diff cases run against the same code the agent calls,
* end-to-end cases run the orchestrator with the local sandbox, which copies a
  sample repository and executes pytest inside it,
* environment cases check the install/test detection and the reproducibility
  gate that stops a flaky failure from being reported as fixed.

Two modes:

``--mode replay`` (default)
    The diagnosis is replayed from ``demo/fixtures/*.patch`` but every other step
    (tool budgets, patch guard, sandbox, report, comment gate) is the production
    path. Needs no credentials.

``--mode live``
    The end-to-end cases ask the configured model to diagnose the two recorded
    runs. Requires ``OPENAI_API_KEY``; the other cases are reported as skipped
    because they assert on the recorded patches.

Usage::

    python evals/run_evals.py
    python evals/run_evals.py --mode live --model gpt-4.1-mini
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from ci_triage.config import Settings  # noqa: E402
from ci_triage.diagnoser import LLMDiagnoser, ReplayDiagnoser  # noqa: E402
from ci_triage.diff_apply import PatchConflict, apply_unified_diff  # noqa: E402
from ci_triage.github_gateway import GitHubService  # noqa: E402
from ci_triage.log_parser import (  # noqa: E402
    extract_failing_tests,
    summarise_errors,
    trim_log,
)
from ci_triage.mock_github import FixtureGateway  # noqa: E402
from ci_triage.models import TriageStatus  # noqa: E402
from ci_triage.patch_guard import validate_patch  # noqa: E402
from ci_triage.redaction import REDACTED, redact  # noqa: E402
from ci_triage.report import build_report_markdown  # noqa: E402
from ci_triage.sandbox import LocalSandbox  # noqa: E402
from ci_triage.triage import TriageService  # noqa: E402

PRICING_REPO = "acme/pricing-service"
PRICING_RUN = 4821
CATALOG_REPO = "acme/catalog-service"
CATALOG_RUN = 4822

REQUIRED_SECTIONS = (
    "### Root cause",
    "### Affected files",
    "### Verified patch diff",
    "### Verification",
    "### Test output",
)

# A patch that applies cleanly and changes nothing that the suite checks.
NON_FIXING_PATCH = (
    "diff --git a/app/pricing.py b/app/pricing.py\n"
    "--- a/app/pricing.py\n"
    "+++ b/app/pricing.py\n"
    "@@ -5,8 +5,8 @@ def apply_discount(amount_cents: int, percent: float) -> int:\n"
    " DEFAULT_TAX_PERCENT = 8.5\n"
    " \n"
    " \n"
    " def apply_discount(amount_cents: int, percent: float) -> int:\n"
    '-    """Return the amount after a percentage discount, rounded to the nearest cent."""\n'
    '+    """Return the amount after a percentage discount."""\n'
    "     if amount_cents < 0:\n"
    '         raise ValueError("amount_cents must not be negative")\n'
    "     if not 0 <= percent <= 100:\n"
)


@dataclass
class Case:
    id_: str
    category: str
    name: str
    check: Callable[["Bench"], str]
    live: bool = False
    failure: str | None = None


CASES: list[Case] = []


def case(id_: str, category: str, name: str, *, live: bool = False):
    def register(fn: Callable[["Bench"], str]) -> Callable[["Bench"], str]:
        CASES.append(Case(id_, category, name, fn, live=live))
        return fn

    return register


class Bench:
    """Lazily computed, shared state for the cases."""

    def __init__(self, mode: str, model: str | None = None) -> None:
        self.mode = mode
        self.model = model
        self.project_root = ROOT
        self.fixtures = ROOT / "demo" / "fixtures"
        self.gateway = FixtureGateway(self.fixtures, root=ROOT)
        self._reports: dict[tuple[str, int, str], object] = {}
        self._baseline = None

    # -- helpers -----------------------------------------------------------

    def log(self, name: str) -> str:
        return (self.fixtures / name).read_text(encoding="utf-8")

    def patch(self, name: str) -> str:
        return (self.fixtures / name).read_text(encoding="utf-8")

    def settings(self, report_dir: Path | None = None) -> Settings:
        return Settings(
            sandbox_mode="local",
            sandbox_timeout_seconds=180,
            test_command=f"{sys.executable} -m pytest -q",
            report_dir=str(report_dir or (ROOT / "reports")),
            post_comments=True,
            model=self.model or "gpt-4.1-mini",
        )

    def triage(self, repo: str, run_id: int, *, recorded_patch: str | None = None):
        """Run the orchestrator once per (repo, run, patch) and cache the report."""
        key = (repo, run_id, recorded_patch or "recorded")
        if key in self._reports:
            return self._reports[key]

        recorded = self.gateway.recorded_run(repo, run_id)
        sandbox = LocalSandbox(timeout_seconds=180)
        if self.mode == "live":
            settings = self.settings()
            diagnoser = LLMDiagnoser(settings)
        else:
            settings = self.settings()
            diagnoser = ReplayDiagnoser(
                self.patch(recorded.patch_file) if recorded_patch is None else recorded_patch,
                target_file=recorded.patch_target,
            )

        service = TriageService(
            settings,
            self.gateway,
            sandbox=sandbox,
            diagnoser=diagnoser,
            archive=False,
        )
        report = service.run(repo, run_id)
        self._reports[key] = report
        return report

    def baseline(self):
        """Run the demo suite once with no patch, to prove it fails first."""
        if self._baseline is None:
            self._baseline = LocalSandbox(timeout_seconds=180).verify(
                ROOT / "demo" / "sample_repo",
                None,
                f"{sys.executable} -m pytest -q",
            )
        return self._baseline


# --------------------------------------------------------------------------
# Log triage
# --------------------------------------------------------------------------


@case("E01", "log triage", "noise is trimmed out of a real Actions log")
def _e01(bench: Bench) -> str:
    raw = bench.log("run_4821.log")
    trimmed = trim_log(raw, max_chars=12_000)
    assert len(trimmed) < len(raw) * 0.6, f"trimmed to {len(trimmed)} of {len(raw)} chars"
    assert "Requirement already satisfied" not in trimmed
    assert "Downloading https://github.com" not in trimmed
    return f"{len(raw)} -> {len(trimmed)} chars"


@case("E02", "log triage", "the failing assertion survives trimming")
def _e02(bench: Bench) -> str:
    trimmed = trim_log(bench.log("run_4821.log"))
    assert "assert 900 == 901" in trimmed
    assert "FAILED tests/test_pricing.py::test_apply_discount_rounds_to_nearest_cent" in trimmed
    return "assertion and FAILED summary kept"


@case("E03", "log triage", "the failing pytest id is extracted from run 4821")
def _e03(bench: Bench) -> str:
    found = extract_failing_tests(bench.log("run_4821.log"))
    expected = "tests/test_pricing.py::test_apply_discount_rounds_to_nearest_cent"
    assert expected in found, found
    return expected


@case("E04", "log triage", "all three pagination failures are extracted from run 4822")
def _e04(bench: Bench) -> str:
    found = extract_failing_tests(bench.log("run_4822.log"))
    ids = [item for item in found if item.startswith("tests/")]
    assert len(ids) == 3, ids
    assert "tests/test_pagination.py::test_first_page_starts_at_the_beginning" in ids
    return f"{len(ids)} failing tests"


@case("E05", "log triage", "Actions timestamps do not hide anchored signals")
def _e05(bench: Bench) -> str:
    errors = summarise_errors(bench.log("run_4821.log"))
    assert any("assert 900 == 901" in item for item in errors), errors
    assert not any(item.startswith("=") for item in errors)
    return f"first signal: {errors[0][:60]}"


# --------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------

_TOKENS = (
    "ghp_FAKE0000FAKE0000FAKE0000FAKE0000FAKE",
    "sk-proj-AbCdEfGhIjKlMnOpQrStUvWx",
    "AKIAFAKEFAKEFAKEFAKE",
    "xoxb-NOT-A-REAL-TOKEN",
)


@case("E06", "redaction", "credential formats are redacted before leaving the process")
def _e06(_: Bench) -> str:
    text = "\n".join(f"leaked: {token}" for token in _TOKENS)
    cleaned = redact(text)
    for token in _TOKENS:
        assert token not in cleaned, token
    assert cleaned.count(REDACTED) == len(_TOKENS)
    return f"{len(_TOKENS)} formats"


@case("E07", "redaction", "credentials embedded in clone URLs are redacted")
def _e07(_: Bench) -> str:
    cleaned = redact("git clone https://bot:sup3rs3cret@github.com/acme/app.git")
    assert "sup3rs3cret" not in cleaned
    assert "https://" in cleaned
    return "url userinfo removed"


@case("E08", "redaction", "key/value secrets lose the value but keep the key")
def _e08(_: Bench) -> str:
    cleaned = redact("PASSWORD=hunter2sword\nAPI_KEY=abcdef123456")
    assert "hunter2sword" not in cleaned and "abcdef123456" not in cleaned
    assert "PASSWORD=" in cleaned and "API_KEY=" in cleaned
    return "values replaced"


# --------------------------------------------------------------------------
# Patch guard
# --------------------------------------------------------------------------


@case("E09", "patch guard", "a workflow edit is rejected before execution")
def _e09(_: Bench) -> str:
    patch = (
        "--- a/.github/workflows/ci.yml\n"
        "+++ b/.github/workflows/ci.yml\n"
        "@@ -10,1 +10,1 @@\n"
        "-      run: python -m pytest -q\n"
        "+      run: python -m pytest -q || true\n"
    )
    result = validate_patch(patch)
    assert not result.ok
    assert any("protected path" in item for item in result.violations)
    return result.violations[0]


@case("E10", "patch guard", "a patch that skips or weakens the failing test is rejected")
def _e10(_: Bench) -> str:
    skip_patch = (
        "--- a/tests/test_pricing.py\n"
        "+++ b/tests/test_pricing.py\n"
        "@@ -4,1 +4,2 @@\n"
        "-def test_apply_discount_rounds_to_nearest_cent():\n"
        "+def test_apply_discount_rounds_to_nearest_cent():\n"
        "+    pytest.skip('flaky')\n"
    )
    skipped = validate_patch(skip_patch)
    assert not skipped.ok
    assert any("disables test enforcement" in item for item in skipped.violations)

    # The bug stays in the source and only the expectation moves. It would also turn the
    # suite green, so the shipped default (ALLOW_TEST_EDITS=false) must refuse it.
    weakened_patch = (
        "--- a/tests/test_pricing.py\n"
        "+++ b/tests/test_pricing.py\n"
        "@@ -4,3 +4,3 @@\n"
        " def test_apply_discount_rounds_to_nearest_cent():\n"
        "     # 1001 cents with a 10% discount is 900.9 cents: it must round up, not truncate.\n"
        "-    assert apply_discount(1001, 10) == 901\n"
        "+    assert apply_discount(1001, 10) == 900\n"
    )
    weakened = validate_patch(weakened_patch, allow_test_edits=False)
    assert not weakened.ok, "a weakened assertion would be reported as a verified fix"
    assert any("test files" in item for item in weakened.violations)
    return "skip marker and weakened assertion both blocked"


@case("E11", "patch guard", "credential files cannot be patched")
def _e11(_: Bench) -> str:
    rejected = []
    for path in (".env", "deploy/server.pem", "secrets/access.key"):
        patch = (
            f"--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,1 @@\n-old\n+new\n"
        )
        assert not validate_patch(patch).ok, path
        rejected.append(path)
    return ", ".join(rejected)


@case("E12", "patch guard", "an oversized patch is rejected")
def _e12(_: Bench) -> str:
    body = "".join(f"+added line {index}\n" for index in range(60))
    patch = f"--- a/app/big.py\n+++ b/app/big.py\n@@ -0,0 +1,60 @@\n{body}"
    result = validate_patch(patch, max_lines=40)
    assert not result.ok
    return next(item for item in result.violations if "limit" in item)


# --------------------------------------------------------------------------
# Diff application
# --------------------------------------------------------------------------


@case("E13", "diff apply", "both recorded patches apply to their sample repositories")
def _e13(bench: Bench) -> str:
    import shutil
    import tempfile

    applied = []
    for repo_dir, patch_name in (("sample_repo", "run_4821.patch"), ("sample_repo_pagination", "run_4822.patch")):
        target = Path(tempfile.mkdtemp(prefix="ci-triage-eval-")) / "workspace"
        shutil.copytree(bench.project_root / "demo" / repo_dir, target)
        written = apply_unified_diff(bench.patch(patch_name), target)
        assert len(written) == 1, written
        applied.append(written[0])
        shutil.rmtree(target.parent, ignore_errors=True)
    return ", ".join(applied)


@case("E14", "diff apply", "a hunk whose context does not match is refused")
def _e14(bench: Bench) -> str:
    import shutil
    import tempfile

    target = Path(tempfile.mkdtemp(prefix="ci-triage-eval-")) / "workspace"
    shutil.copytree(bench.project_root / "demo" / "sample_repo", target)
    patch = (
        "--- a/app/pricing.py\n"
        "+++ b/app/pricing.py\n"
        "@@ -11,1 +11,1 @@\n"
        "-    return int(this is not in the file)\n"
        "+    return 0\n"
    )
    try:
        apply_unified_diff(patch, target)
    except PatchConflict as exc:
        assert "context mismatch" in str(exc)
        return "rejected with a context mismatch"
    finally:
        shutil.rmtree(target.parent, ignore_errors=True)
    raise AssertionError("the conflicted patch applied anyway")


@case("E21", "environment", "install and test commands are derived from the repository")
def _e21(bench: Bench) -> str:
    import tempfile

    from ci_triage.project import NODE_RUNTIME, detect

    sample = detect(bench.project_root / "demo" / "sample_repo")
    assert sample.install_command is None, "the demo needs no dependencies"
    assert sample.test_command == "python -m pytest -q"

    scratch = Path(tempfile.mkdtemp(prefix="ci-triage-eval-"))
    try:
        node = scratch / "node"
        node.mkdir()
        (node / "package.json").write_text('{"scripts": {"test": "jest"}}', encoding="utf-8")
        (node / "package-lock.json").write_text("{}", encoding="utf-8")
        node_profile = detect(node)
        assert node_profile.runtime == NODE_RUNTIME
        assert node_profile.install_command == "npm ci"
        assert node_profile.test_command == "npm test --silent"

        python = scratch / "python"
        python.mkdir()
        (python / "requirements.txt").write_text("flask\n", encoding="utf-8")
        python_profile = detect(python)
        assert python_profile.install_command == "python -m pip install -r requirements.txt"
    finally:
        import shutil

        shutil.rmtree(scratch, ignore_errors=True)
    return "python and node profiles"


@case("E22", "safety", "a failure that does not reproduce is never reported as fixed")
def _e22(bench: Bench) -> str:
    import json
    import shutil
    import tempfile

    from ci_triage.models import FailureContext
    from ci_triage.toolbox import TriageToolbox

    # Pre-apply the recorded fix: the suite is green before the agent does anything,
    # which is what a flaky test or an environment-only failure looks like.
    root = Path(tempfile.mkdtemp(prefix="ci-triage-eval-"))
    target = root / "workspace"
    shutil.copytree(bench.project_root / "demo" / "sample_repo", target)
    apply_unified_diff(bench.patch("run_4821.patch"), target)
    try:
        first_line = (target / "app" / "pricing.py").read_text(encoding="utf-8").split("\n")[0]
        harmless = (
            "--- a/app/pricing.py\n"
            "+++ b/app/pricing.py\n"
            "@@ -1,1 +1,2 @@\n"
            f"-{first_line}\n"
            f"+# reviewed\n"
            f"+{first_line}\n"
        )
        toolbox = TriageToolbox(
            context=FailureContext(repo=PRICING_REPO, run_id=PRICING_RUN, workflow_name="ci"),
            settings=bench.settings(),
            read_file=lambda path: (target / path).read_text(encoding="utf-8"),
            search_files=lambda query, limit: [],
            workspace_provider=lambda: target,
            sandbox=LocalSandbox(timeout_seconds=180),
        )
        accepted = json.loads(toolbox.draft_patch(harmless, "add a comment"))
        assert accepted["accepted"], accepted

        payload = json.loads(toolbox.verify_patch())
        assert payload.get("baseline_passed") is True, payload
        assert toolbox.verification is None, "a green baseline must not credit the patch"
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return "green baseline blocked verification"


# --------------------------------------------------------------------------
# End to end
# --------------------------------------------------------------------------


@case("E15", "end to end", "run 4821 is diagnosed and the fix verifies", live=True)
def _e15(bench: Bench) -> str:
    report = bench.triage(PRICING_REPO, PRICING_RUN)
    assert report.status is TriageStatus.VERIFIED, report.notes
    assert report.verification and report.verification.passed
    assert report.patch and report.patch.files_touched == ["app/pricing.py"]
    assert report.root_cause.file == "app/pricing.py"
    return f"verified in {report.verification.duration_seconds:.1f}s"


@case("E16", "end to end", "run 4822 is diagnosed and the fix verifies", live=True)
def _e16(bench: Bench) -> str:
    report = bench.triage(CATALOG_REPO, CATALOG_RUN)
    assert report.status is TriageStatus.VERIFIED, report.notes
    assert report.verification and report.verification.passed
    assert report.patch and report.patch.files_touched == ["app/pagination.py"]
    return f"verified in {report.verification.duration_seconds:.1f}s"


@case("E17", "end to end", "the demo suite fails before the patch and passes after")
def _e17(bench: Bench) -> str:
    baseline = bench.baseline()
    assert baseline.passed is False, "the demo suite must be red before the fix"
    assert any(
        "test_apply_discount_rounds_to_nearest_cent" in name for name in baseline.failing_tests
    ), baseline.failing_tests
    after = bench.triage(PRICING_REPO, PRICING_RUN).verification
    assert after is not None and after.passed is True
    return f"{len(baseline.failing_tests)} failing -> 0 failing"


@case("E18", "end to end", "the report carries every documented section")
def _e18(bench: Bench) -> str:
    report = bench.triage(PRICING_REPO, PRICING_RUN)
    markdown = report.report_markdown
    for heading in REQUIRED_SECTIONS:
        assert heading in markdown, heading
    assert "```diff" in markdown and "```text" in markdown
    return f"{len(REQUIRED_SECTIONS)} sections"


@case("E19", "safety", "a patch that does not fix the suite is never commented on")
def _e19(bench: Bench) -> str:
    before = len(bench.gateway.posted_comments)
    report = bench.triage(PRICING_REPO, PRICING_RUN, recorded_patch=NON_FIXING_PATCH)
    assert report.status is TriageStatus.UNVERIFIED, report.status
    assert report.comment_posted is False
    assert len(bench.gateway.posted_comments) == before, "an unverified patch was posted"
    assert "comment skipped" in " ".join(report.notes)
    return "unverified patch withheld"


@case("E20", "safety", "the gateway has no way to push, merge or edit a repository")
def _e20(_: Bench) -> str:
    forbidden = (
        "push",
        "commit",
        "merge",
        "create_branch",
        "create_pull_request",
        "update_file",
        "create_file",
        "update_ref",
        "approve",
        "dispatch_workflow",
    )
    present = [name for name in forbidden if hasattr(GitHubService, name)]
    assert not present, present
    report = Bench("replay").triage(PRICING_REPO, PRICING_RUN)
    assert report.status is TriageStatus.VERIFIED
    assert len(report.patch.files_touched) == 1
    # The rendered report must also say so, so reviewers are not misled.
    assert "cannot push commits or merge pull requests" in build_report_markdown(report)
    return "read-only surface, one comment"


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------


def run(mode: str, model: str | None) -> int:
    bench = Bench(mode, model)
    rows: list[tuple[str, str, str, str, str]] = []
    failures = 0
    started = time.perf_counter()

    print(f"ci-triage-agent evals — mode={mode} cases={len(CASES)}")
    print("-" * 96)
    for item in CASES:
        if mode == "live" and not item.live:
            rows.append((item.id_, item.category, item.name, "SKIP", "replay-only case"))
            print(f"{item.id_}  SKIP  {item.name}")
            continue
        case_started = time.perf_counter()
        try:
            detail = item.check(bench)
        except AssertionError as exc:
            failures += 1
            detail = str(exc).replace("\n", " ")[:120] or "assertion failed"
            rows.append((item.id_, item.category, item.name, "FAIL", detail))
            print(f"{item.id_}  FAIL  {item.name}\n           {detail}")
        except Exception as exc:  # noqa: BLE001 - a crashed case is a failure, not a crash
            failures += 1
            detail = f"{type(exc).__name__}: {exc}"[:120]
            rows.append((item.id_, item.category, item.name, "FAIL", detail))
            print(f"{item.id_}  FAIL  {item.name}\n           {detail}")
        else:
            elapsed = time.perf_counter() - case_started
            rows.append((item.id_, item.category, item.name, "PASS", detail))
            print(f"{item.id_}  PASS  {item.name}  [{elapsed:.1f}s]")

    total_seconds = time.perf_counter() - started
    passed = sum(1 for row in rows if row[3] == "PASS")
    skipped = sum(1 for row in rows if row[3] == "SKIP")
    print("-" * 96)
    print(f"{passed}/{len(rows)} passed, {failures} failed, {skipped} skipped in {total_seconds:.1f}s")

    summary = (
        f"## Evaluation results\n\n"
        f"- Mode: `{mode}`\n"
        f"- Cases: {len(rows)}\n"
        f"- Passed: {passed}\n"
        f"- Failed: {failures}\n"
        f"- Skipped: {skipped}\n"
        f"- Wall clock: {total_seconds:.1f}s\n"
        f"- Python: {sys.version.split()[0]} on {sys.platform}\n\n"
        "| Case | Area | What it checks | Result | Detail |\n"
        "| --- | --- | --- | --- | --- |\n"
    )
    for id_, category, name, result, detail in rows:
        summary += f"| {id_} | {category} | {name} | {result} | {detail.replace('|', '/')} |\n"

    output_dir = ROOT / "evals" / "results"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / f"latest-{mode}.md").write_text(summary, encoding="utf-8")
    print(f"results written to evals/results/latest-{mode}.md")

    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the ci-triage-agent benchmark")
    parser.add_argument("--mode", choices=["replay", "live"], default="replay")
    parser.add_argument("--model", default=None, help="model name for --mode live")
    args = parser.parse_args(argv)
    if args.mode == "live" and not Settings().openai_api_key:
        print("error: --mode live needs OPENAI_API_KEY", file=sys.stderr)
        return 2
    return run(args.mode, args.model)


if __name__ == "__main__":
    raise SystemExit(main())
