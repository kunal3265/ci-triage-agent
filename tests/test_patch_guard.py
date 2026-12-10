"""The patch guard: what may never reach the sandbox."""

from __future__ import annotations

import pytest

from ci_triage.patch_guard import validate_patch

CLEAN_PATCH = (
    "--- a/app/pricing.py\n"
    "+++ b/app/pricing.py\n"
    "@@ -11,1 +11,1 @@\n"
    "-    return int(amount_cents * (1 - percent / 100))\n"
    "+    return round(amount_cents * (1 - percent / 100))\n"
)


def test_a_minimal_source_change_is_accepted() -> None:
    result = validate_patch(CLEAN_PATCH)
    assert result.ok, result.violations
    assert result.files == ["app/pricing.py"]
    assert result.added_lines == 1
    assert result.removed_lines == 1


def test_workflow_changes_are_rejected() -> None:
    patch = (
        "--- a/.github/workflows/ci.yml\n"
        "+++ b/.github/workflows/ci.yml\n"
        "@@ -5,1 +5,1 @@\n"
        "-  run: pytest\n"
        "+  run: pytest || true\n"
    )
    result = validate_patch(patch)
    assert not result.ok
    assert any("protected path" in item for item in result.violations)


@pytest.mark.parametrize(
    "added",
    [
        "+    pytest.skip('flaky')",
        "+    @pytest.mark.xfail(reason='not today')",
        "+    @unittest.skip('slow')",
        "+    it.skip('cart totals', () => {})",
        "+    #[ignore]",
        "+  continue-on-error: true",
    ],
)
def test_patches_that_disable_tests_are_rejected(added: str) -> None:
    patch = (
        "--- a/tests/test_pricing.py\n"
        "+++ b/tests/test_pricing.py\n"
        "@@ -4,1 +4,1 @@\n"
        "-def test_apply_discount_rounds_to_nearest_cent():\n"
        f"{added}\n"
    )
    result = validate_patch(patch)
    assert not result.ok
    assert any("disables test enforcement" in item for item in result.violations)


def test_secret_and_environment_files_are_rejected() -> None:
    for path in (".env", ".env.production", "deploy/service.pem", "certs/server.key"):
        patch = (
            f"--- a/{path}\n"
            f"+++ b/{path}\n"
            "@@ -1,1 +1,1 @@\n"
            "-placeholder\n"
            "+replacement\n"
        )
        result = validate_patch(patch)
        assert not result.ok, f"{path} must be rejected"


def test_oversized_patches_are_rejected() -> None:
    body = "".join(f"+line {index}\n" for index in range(40))
    patch = f"--- a/app/big.py\n+++ b/app/big.py\n@@ -0,0 +1,40 @@\n{body}"
    assert validate_patch(patch, max_lines=25).ok is False


def test_too_many_files_are_rejected() -> None:
    parts = [
        f"--- a/app/f{index}.py\n+++ b/app/f{index}.py\n@@ -1,1 +1,1 @@\n-a\n+b\n"
        for index in range(4)
    ]
    result = validate_patch("".join(parts), max_files=3)
    assert not result.ok
    assert any("files (limit 3)" in item for item in result.violations)


def test_test_file_edits_are_allowed_but_flagged() -> None:
    patch = (
        "--- a/tests/test_pricing.py\n"
        "+++ b/tests/test_pricing.py\n"
        "@@ -1,1 +1,1 @@\n"
        "-assert apply_discount(1001, 10) == 900\n"
        "+assert apply_discount(1001, 10) == 901\n"
    )
    result = validate_patch(patch)
    assert result.ok
    assert any("edits test files" in item for item in result.warnings)


def test_test_file_edits_can_be_forbidden_entirely() -> None:
    patch = (
        "--- a/tests/test_pricing.py\n"
        "+++ b/tests/test_pricing.py\n"
        "@@ -1,1 +1,1 @@\n"
        "-assert apply_discount(1001, 10) == 900\n"
        "+assert apply_discount(1001, 10) == 901\n"
    )
    result = validate_patch(patch, allow_test_edits=False)
    assert not result.ok


def test_dependency_manifest_changes_are_flagged() -> None:
    patch = (
        "--- a/requirements.txt\n"
        "+++ b/requirements.txt\n"
        "@@ -1,1 +1,1 @@\n"
        "-pytest==8.3.4\n"
        "+pytest==9.0.0\n"
    )
    result = validate_patch(patch)
    assert result.ok
    assert any("dependency manifests" in item for item in result.warnings)


def test_malformed_and_empty_diffs_are_rejected() -> None:
    assert not validate_patch("").ok
    assert not validate_patch("   \n").ok
    malformed = validate_patch("this is not a diff at all\n")
    assert not malformed.ok
    assert any("invalid unified diff" in item for item in malformed.violations)


def test_recorded_patches_pass_the_guard(fixtures_dir) -> None:
    for name in ("run_4821.patch", "run_4822.patch", "run_4823.patch"):
        patch = (fixtures_dir / name).read_text(encoding="utf-8")
        result = validate_patch(patch)
        assert result.ok, result.violations
        assert len(result.files) == 1
