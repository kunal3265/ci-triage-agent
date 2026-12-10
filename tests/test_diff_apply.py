"""The unified-diff applier used inside the sandbox."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from ci_triage.diff_apply import PatchConflict, apply_unified_diff, parse_unified_diff


def test_parse_reads_hunk_headers() -> None:
    diff = (
        "diff --git a/app/x.py b/app/x.py\n"
        "index 1234567..89abcde 100644\n"
        "--- a/app/x.py\n"
        "+++ b/app/x.py\n"
        "@@ -11,3 +11,3 @@ def apply_discount(...):\n"
        " context\n"
        "-old\n"
        "+new\n"
        " context\n"
    )
    patches = parse_unified_diff(diff)
    assert len(patches) == 1
    assert patches[0].path == "app/x.py"
    assert patches[0].hunks[0].old_start == 11
    assert patches[0].hunks[0].old_length == 3
    assert patches[0].hunks[0].new_length == 3


def test_apply_rewrites_the_target_file(tmp_path: Path) -> None:
    target = tmp_path / "app" / "greet.py"
    target.parent.mkdir()
    target.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    diff = (
        "--- a/app/greet.py\n"
        "+++ b/app/greet.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def greet():\n"
        "-    return 'hi'\n"
        "+    return 'hello'\n"
    )
    written = apply_unified_diff(diff, tmp_path)

    assert written == ["app/greet.py"]
    assert target.read_text(encoding="utf-8") == "def greet():\n    return 'hello'\n"


def test_apply_creates_a_new_file(tmp_path: Path) -> None:
    diff = (
        "--- /dev/null\n"
        "+++ b/app/new.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+one = 1\n"
        "+two = 2\n"
    )
    apply_unified_diff(diff, tmp_path)
    assert (tmp_path / "app" / "new.py").read_text(encoding="utf-8") == "one = 1\ntwo = 2\n"


def test_apply_deletes_a_file(tmp_path: Path) -> None:
    target = tmp_path / "obsolete.py"
    target.write_text("gone\n", encoding="utf-8")
    diff = "--- a/obsolete.py\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-gone\n"
    apply_unified_diff(diff, tmp_path)
    assert not target.exists()


def test_context_mismatch_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    diff = (
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        " alpha\n"
        "-gamma\n"
        "+delta\n"
    )
    with pytest.raises(PatchConflict, match="context mismatch"):
        apply_unified_diff(diff, tmp_path)

    assert target.read_text(encoding="utf-8") == "alpha\nbeta\n", "the file must be untouched"


def test_path_traversal_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "workspace").mkdir()
    diff = "--- a/../escape.py\n+++ b/../escape.py\n@@ -1,1 +1,1 @@\n-a\n+b\n"
    with pytest.raises(PatchConflict, match="path traversal"):
        apply_unified_diff(diff, tmp_path / "workspace")


def test_absolute_paths_are_rejected(tmp_path: Path) -> None:
    diff = "--- /etc/passwd\n+++ /etc/passwd\n@@ -1,1 +1,1 @@\n-a\n+b\n"
    with pytest.raises(PatchConflict, match="absolute"):
        apply_unified_diff(diff, tmp_path)


def test_truncated_hunk_is_rejected() -> None:
    diff = "--- a/x.py\n+++ b/x.py\n@@ -1,4 +1,4 @@\n context\n"
    with pytest.raises(PatchConflict):
        parse_unified_diff(diff)


def test_binary_and_empty_diffs_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(PatchConflict):
        apply_unified_diff("", tmp_path)
    with pytest.raises(PatchConflict):
        parse_unified_diff("Binary files a/logo.png and b/logo.png differ\n")


@pytest.mark.parametrize(
    ("repo_name", "patch_name", "expected"),
    [
        ("sample_repo", "run_4821.patch", "    return round(amount_cents * (1 - percent / 100))\n"),
        (
            "sample_repo_pagination",
            "run_4822.patch",
            "    start = (page - 1) * per_page\n",
        ),
        ("sample_repo_node", "run_4823.patch", "    total += nextDelay(attempt);\n"),
    ],
)
def test_recorded_patches_apply_to_the_sample_repositories(
    project_root: Path, tmp_path: Path, repo_name: str, patch_name: str, expected: str
) -> None:
    workspace = tmp_path / repo_name
    shutil.copytree(project_root / "demo" / repo_name, workspace)
    patch = (project_root / "demo" / "fixtures" / patch_name).read_text(encoding="utf-8")

    written = apply_unified_diff(patch, workspace)

    assert len(written) == 1
    assert expected in (workspace / written[0]).read_text(encoding="utf-8")
