"""The local sandbox: real test execution against real copies of the sample repos."""

from __future__ import annotations

import sys
from pathlib import Path

from ci_triage.sandbox import LocalSandbox

PRICING_TEST = "test_apply_discount_rounds_to_nearest_cent"


def test_failing_suite_is_reported_as_failing(
    sample_repo: Path, fixtures_dir: Path, test_command: str
) -> None:
    sandbox = LocalSandbox(timeout_seconds=180)

    result = sandbox.verify(sample_repo, None, test_command)

    assert result.passed is False
    assert result.exit_code == 1
    assert result.runner == "local-subprocess"
    assert any(PRICING_TEST in name for name in result.failing_tests)
    assert "assert 900 == 901" in result.output_excerpt


def test_patch_makes_the_same_suite_pass(
    sample_repo: Path, fixtures_dir: Path, test_command: str
) -> None:
    patch = (fixtures_dir / "run_4821.patch").read_text(encoding="utf-8")
    sandbox = LocalSandbox(timeout_seconds=180)

    result = sandbox.verify(sample_repo, patch, test_command)

    assert result.passed is True, result.output_excerpt
    assert result.exit_code == 0
    assert result.failing_tests == []


def test_the_source_tree_is_never_modified(sample_repo: Path, fixtures_dir: Path, test_command: str) -> None:
    before = (sample_repo / "app" / "pricing.py").read_text(encoding="utf-8")
    patch = (fixtures_dir / "run_4821.patch").read_text(encoding="utf-8")

    LocalSandbox(timeout_seconds=180).verify(sample_repo, patch, test_command)

    after = (sample_repo / "app" / "pricing.py").read_text(encoding="utf-8")
    assert after == before
    assert "return int(amount_cents" in after


def test_a_patch_that_does_not_apply_is_reported_not_raised(
    sample_repo: Path, test_command: str
) -> None:
    patch = (
        "--- a/app/pricing.py\n"
        "+++ b/app/pricing.py\n"
        "@@ -11,1 +11,1 @@\n"
        "-    return this line does not exist\n"
        "+    return 0\n"
    )

    result = LocalSandbox(timeout_seconds=60).verify(sample_repo, patch, test_command)

    assert result.passed is False
    assert result.exit_code is None
    assert "did not apply" in result.output_excerpt


def test_timeout_is_enforced(tmp_path: Path) -> None:
    # A script rather than a `-c` payload: shlex strips quotes under POSIX rules,
    # so an unquoted `-c` argument only survives on Windows and would otherwise
    # fail instantly instead of hanging.
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "block_forever.py").write_text(
        "import time\n\ntime.sleep(30)\n", encoding="utf-8"
    )

    result = LocalSandbox(timeout_seconds=1).verify(
        workspace, None, f"{sys.executable} block_forever.py"
    )

    assert result.timed_out is True
    assert result.passed is False
