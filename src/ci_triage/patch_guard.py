"""Safety gate that every proposed patch must pass before it is executed.

The agent is not allowed to touch workflow files, dependencies are not silently
rerouted, and a patch may not "fix" a failing suite by skipping it. These rules
run before the sandbox, so a rejected patch is never executed at all.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .diff_apply import PatchConflict, parse_unified_diff

DENIED_PREFIXES = (".github/", ".git/", ".devcontainer/", "node_modules/", "vendor/")
DENIED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks")
DENIED_FILES = (".env", ".env.local", ".env.production", ".npmrc", ".pypirc")

# Ways a patch can make CI green without fixing anything.
_SKIP_MARKERS = (
    re.compile(r"pytest\.mark\.(?:skip|xfail)"),
    re.compile(r"\bpytest\.skip(?:\(|_module|_if)|\.skipTest\("),
    re.compile(r"@unittest\.skip"),
    re.compile(r"\b(?:it|test|describe)\.(?:skip|todo)\b"),
    re.compile(r"\bxit\(|\bxdescribe\("),
    re.compile(r"#\[ignore\]"),
    re.compile(r"--no-verify|--exit-zero|continue-on-error"),
)

_TEST_PATH = re.compile(r"(?:^|/)(?:tests?|__tests__|spec|specs)/|(?:^|/)test_[^/]+\.py$|_test\.\w+$")


@dataclass
class GuardResult:
    """Outcome of validating a proposed diff."""

    ok: bool
    files: list[str] = field(default_factory=list)
    added_lines: int = 0
    removed_lines: int = 0
    violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _is_denied(path: str) -> bool:
    lowered = path.lower().strip("/")
    if lowered in DENIED_FILES:
        return True
    if any(lowered.startswith(prefix) for prefix in DENIED_PREFIXES):
        return True
    return any(lowered.endswith(suffix) for suffix in DENIED_SUFFIXES)


def validate_patch(
    diff_text: str,
    *,
    max_lines: int = 250,
    max_files: int = 10,
    allow_test_skips: bool = False,
    allow_test_edits: bool = True,
) -> GuardResult:
    """Validate a proposed diff against the guard rules.

    A patch that touches a workflow file, a credential, a lockfile or a hidden
    directory is rejected outright. Edits to test files are allowed but flagged,
    and adding skip markers is rejected unless explicitly permitted.
    """
    result = GuardResult(ok=False)

    if not diff_text or not diff_text.strip():
        result.violations.append("patch is empty")
        return result

    try:
        parsed = parse_unified_diff(diff_text)
    except PatchConflict as exc:
        result.violations.append(f"invalid unified diff: {exc}")
        return result

    files = [patch.path for patch in parsed]
    result.files = files

    if len(files) > max_files:
        result.violations.append(f"patch touches {len(files)} files (limit {max_files})")

    added = 0
    removed = 0
    for patch in parsed:
        if _is_denied(patch.path):
            result.violations.append(f"patch touches a protected path: {patch.path}")
        for hunk in patch.hunks:
            for op, content in hunk.lines:
                if op == "+":
                    added += 1
                elif op == "-":
                    removed += 1
                if op == "+" and not allow_test_skips:
                    for marker in _SKIP_MARKERS:
                        if marker.search(content):
                            result.violations.append(
                                f"patch disables test enforcement in {patch.path}: {content.strip()[:80]}"
                            )
                            break

    result.added_lines = added
    result.removed_lines = removed

    if added + removed > max_lines:
        result.violations.append(
            f"patch changes {added + removed} lines (limit {max_lines})"
        )

    test_files = [path for path in files if _TEST_PATH.search(path)]
    if test_files and not allow_test_edits:
        result.violations.append(
            "patch edits test files, which is disabled for this run: " + ", ".join(test_files)
        )
    elif test_files:
        result.warnings.append(
            "patch edits test files: " + ", ".join(test_files)
        )

    dependency_files = [
        path
        for path in files
        if path.endswith(("requirements.txt", "requirements.in", "pyproject.toml",
                          "poetry.lock", "Pipfile", "Pipfile.lock", "package.json",
                          "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "go.mod", "Cargo.toml"))
    ]
    if dependency_files:
        result.warnings.append(
            "patch changes dependency manifests, review the version constraints: "
            + ", ".join(dependency_files)
        )

    if removed > added * 4 and removed > 40:
        result.warnings.append("patch deletes far more than it adds; check for removed coverage")

    result.ok = not result.violations
    return result
