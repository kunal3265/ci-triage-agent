"""Install-before-test and the baseline check, on the local sandbox.

These are the two guards that decide whether a real run is trustworthy: a suite
that cannot import its dependencies must say so instead of reporting a failed
patch, and a failure that does not reproduce must never be reported as fixed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ci_triage.config import Settings
from ci_triage.models import (
    FailureContext,
    RootCause,
    TriageReport,
    TriageStatus,
    VerificationResult,
)
from ci_triage.report import build_report_markdown
from ci_triage.sandbox import LocalSandbox
from ci_triage.toolbox import TriageToolbox


def write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


# -- install phase ---------------------------------------------------------


def test_the_install_command_runs_before_the_suite(tmp_path: Path, test_command: str) -> None:
    repo = write(
        tmp_path / "repo",
        {
            # A script rather than a `-c` payload: shlex splits under POSIX rules
            # on Linux, where unquoted quotes in the argument would be dropped
            # and the code would arrive mangled.
            "make_marker.py": (
                "import pathlib\n\n"
                "pathlib.Path('installed.marker').write_text('ok')\n"
            ),
            "tests/test_installed.py": (
                "import pathlib\n\n\n"
                "def test_install_ran():\n"
                "    assert pathlib.Path('installed.marker').exists()\n"
            ),
        },
    )
    install = f"{sys.executable} make_marker.py"

    result = LocalSandbox(timeout_seconds=120, install_command=install).verify(
        repo, None, test_command
    )

    assert result.passed is True, result.output_excerpt
    assert result.install_failed is False


def test_a_failed_install_is_reported_and_the_suite_does_not_run(
    tmp_path: Path, test_command: str
) -> None:
    repo = write(
        tmp_path / "repo",
        {"tests/test_never.py": "def test_never():\n    raise AssertionError('suite ran')\n"},
    )
    install = f"{sys.executable} -m module_that_does_not_exist"

    result = LocalSandbox(timeout_seconds=120, install_command=install).verify(
        repo, None, test_command
    )

    assert result.passed is False
    assert result.install_failed is True
    assert "dependency installation failed" in result.output_excerpt
    assert "module_that_does_not_exist" in result.install_excerpt


# -- baseline check --------------------------------------------------------


REPO_THAT_PASSES = {
    "app.py": "VALUE = 1\n",
    "tests/test_app.py": "from app import VALUE\n\n\ndef test_value():\n    assert VALUE == 1\n",
}

DOCSTRING_PATCH = (
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1,1 +1,2 @@\n"
    "-VALUE = 1\n"
    "+# the value the suite expects\n"
    "+VALUE = 1\n"
)


def make_toolbox(repo: Path, test_command: str, **overrides) -> TriageToolbox:
    settings = Settings(sandbox_mode="local", test_command=test_command)
    if overrides:
        settings = settings.model_copy(update=overrides)
    return TriageToolbox(
        context=FailureContext(repo="acme/example", run_id=1, workflow_name="ci"),
        settings=settings,
        read_file=lambda path: (repo / path).read_text(encoding="utf-8"),
        search_files=lambda query, limit: [],
        workspace_provider=lambda: repo,
        sandbox=LocalSandbox(timeout_seconds=120),
    )


def test_a_suite_that_passes_without_a_patch_blocks_verification(
    tmp_path: Path, test_command: str
) -> None:
    repo = write(tmp_path / "repo", REPO_THAT_PASSES)
    toolbox = make_toolbox(repo, test_command)
    assert json.loads(toolbox.draft_patch(DOCSTRING_PATCH, "clarify the constant"))["accepted"]

    payload = json.loads(toolbox.verify_patch())

    assert payload["baseline_passed"] is True, payload
    assert payload["passed"] is False
    assert "does not reproduce" in payload["reason"]
    assert toolbox.verification is None, "the patch must not be credited for a green baseline"
    assert toolbox.baseline is not None and toolbox.baseline.passed is True


def test_a_reproducible_failure_is_still_verified(tmp_path: Path, test_command: str) -> None:
    repo = write(
        tmp_path / "repo",
        {
            "app.py": "def value():\n    return 0\n",
            "tests/test_app.py": "from app import value\n\n\ndef test_value():\n    assert value() == 1\n",
        },
    )
    patch = (
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def value():\n"
        "-    return 0\n"
        "+    return 1\n"
    )
    toolbox = make_toolbox(repo, test_command)
    assert json.loads(toolbox.draft_patch(patch, "return the expected value"))["accepted"]

    payload = json.loads(toolbox.verify_patch())

    assert payload["passed"] is True, payload
    assert toolbox.baseline is not None and toolbox.baseline.passed is False
    assert toolbox.verification is not None and toolbox.verification.passed is True


def test_the_baseline_check_can_be_switched_off(tmp_path: Path, test_command: str) -> None:
    repo = write(tmp_path / "repo", REPO_THAT_PASSES)
    toolbox = make_toolbox(repo, test_command, baseline_check=False)
    assert json.loads(toolbox.draft_patch(DOCSTRING_PATCH, "clarify the constant"))["accepted"]

    payload = json.loads(toolbox.verify_patch())

    assert payload["passed"] is True, payload
    assert toolbox.baseline is None


# -- report ----------------------------------------------------------------


def report_with(**kwargs) -> TriageReport:
    return TriageReport(
        context=FailureContext(repo="acme/example", run_id=7, workflow_name="ci"),
        root_cause=RootCause(summary="Something failed.", confidence=0.5),
        **kwargs,
    )


def test_the_report_explains_an_install_failure() -> None:
    report = report_with(
        verification=VerificationResult(
            passed=False,
            exit_code=1,
            runner="docker",
            install_failed=True,
            output_excerpt="dependency installation failed",
            install_excerpt="ERROR: Could not find a version that satisfies the requirement xyz",
        ),
        status=TriageStatus.UNVERIFIED,
    )

    markdown = build_report_markdown(report)

    assert "Dependencies could not be installed" in markdown
    assert "Could not find a version" in markdown
    assert "Failed in `docker`" not in markdown, "an install failure is not a test failure"


def test_the_report_explains_a_failure_that_does_not_reproduce() -> None:
    report = report_with(
        baseline=VerificationResult(passed=True, exit_code=0, runner="docker"),
        status=TriageStatus.NOT_REPRODUCIBLE,
    )

    markdown = build_report_markdown(report)

    assert "did not reproduce in a clean checkout" in markdown
    assert "Nothing was verified." in markdown


def test_the_report_proves_a_reproducible_failure() -> None:
    report = report_with(
        baseline=VerificationResult(passed=False, exit_code=1, runner="docker"),
        verification=VerificationResult(passed=True, exit_code=0, runner="docker"),
        status=TriageStatus.VERIFIED,
    )

    markdown = build_report_markdown(report)

    assert "The same suite failed without the patch" in markdown
