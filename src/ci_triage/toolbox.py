"""Tools the agent is allowed to call, with every limit enforced here.

The model never touches the filesystem, the sandbox or the GitHub API directly.
It can only call these methods, each of which validates its input, counts itself
against a budget and records the call in an audit trail. That keeps the blast
radius of a confused or prompt-injected agent to "read a file" and "propose a
diff that the guard then rejects".
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Protocol

from .log_parser import extract_error_locations, to_repo_relative
from .models import FailureContext, PatchProposal, VerificationResult
from .patch_guard import GuardResult, validate_patch
from .redaction import redact

DENIED_READS = (".env", ".pem", ".key", ".p12", ".npmrc", ".pypirc", "id_rsa", "id_ed25519")
MAX_TOOL_RESULT_CHARS = 6_000
# A large file does not fit in one tool result. When the log names a line, show the
# code around it instead of the top of the file, where the bug is never located.
READ_WINDOW_LINES = 60
WINDOWED_FILE_LINES = 200


class ToolBudgetExceeded(RuntimeError):
    """A per-run tool budget was exhausted."""


class Sandbox(Protocol):
    name: str

    def verify(
        self, workspace: Path, patch: str | None, test_command: str | None
    ) -> VerificationResult: ...


def _compact(payload: dict) -> str:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(text) <= MAX_TOOL_RESULT_CHARS:
        return text
    return json.dumps({**payload, "truncated": True,
                       "detail": text[: MAX_TOOL_RESULT_CHARS - 120] + "..."})


class TriageToolbox:
    """Stateful tool implementations for one triage run."""

    def __init__(
        self,
        *,
        context: FailureContext,
        settings,
        read_file: Callable[[str], str],
        search_files: Callable[[str, int], list[str]],
        workspace_provider: Callable[[], Path],
        sandbox: Sandbox,
    ) -> None:
        self.context = context
        self.settings = settings
        self._read_file = read_file
        self._search_files = search_files
        self._workspace_provider = workspace_provider
        self._sandbox = sandbox

        self.audit: list[str] = []
        self.files_read: list[str] = []
        self.patch: PatchProposal | None = None
        self.guard: GuardResult | None = None
        self.verification: VerificationResult | None = None
        self.baseline: VerificationResult | None = None
        self.verify_attempts = 0
        self.read_count = 0
        self._baseline_done = False
        self._seen: set[str] = set()
        self._error_lines: dict[str, int] = {}
        for path, line in extract_error_locations(getattr(context, "log_excerpt", "") or ""):
            if line is not None:
                self._error_lines.setdefault(to_repo_relative(path), line)

    # -- tools -------------------------------------------------------------

    def fetch_failed_logs(self, focus: str = "") -> str:
        """Return the trimmed failure log, optionally narrowed to lines matching ``focus``.

        Args:
            focus: Optional substring such as a test name, error class or file path.
                When set, only matching lines and a little surrounding context are returned.
        """
        self._note("fetch_failed_logs", f"focus={focus!r}")
        if repeat := self._repeat_error("fetch_failed_logs", focus):
            return repeat
        logs = self.context.log_excerpt
        if not focus.strip():
            return _compact({"lines": logs.count("\n"), "log": logs})

        needle = focus.lower()
        source = logs.split("\n")
        hits = [index for index, line in enumerate(source) if needle in line.lower()]
        if not hits:
            return _compact({"matches": 0, "hint": "no line contained that text"})
        keep: set[int] = set()
        for hit in hits[:20]:
            keep.update(range(max(0, hit - 4), min(len(source), hit + 5)))
        excerpt = "\n".join(source[index] for index in sorted(keep))
        return _compact({"matches": len(hits), "log": excerpt})

    def list_changed_files(self) -> str:
        """List the files changed by the pull request, with their diff size."""
        self._note("list_changed_files", "")
        return _compact(
            {
                "files": [
                    {
                        "path": item.filename,
                        "status": item.status,
                        "additions": item.additions,
                        "deletions": item.deletions,
                    }
                    for item in self.context.changed_files
                ],
                "pr_title": self.context.pr_title,
            }
        )

    def read_repository_file(self, path: str) -> str:
        """Read one UTF-8 text file from the repository.

        Args:
            path: Repository-relative path, for example ``app/pricing.py``.
        """
        clean = path.strip().lstrip("/").replace("\\", "/")
        if not clean:
            return _compact({"error": "path is required"})
        lowered = clean.lower()
        if any(lowered.endswith(name) or f"/{name}" in lowered for name in DENIED_READS):
            self._note("read_repository_file", f"{clean} -> denied")
            return _compact({"error": "that path is excluded from agent reads"})

        if repeat := self._repeat_error("read_repository_file", clean):
            return repeat
        if self.read_count >= self.settings.max_file_reads:
            raise ToolBudgetExceeded(
                f"file read budget exhausted ({self.settings.max_file_reads} files)"
            )
        self.read_count += 1
        self._note("read_repository_file", clean)

        try:
            content = redact(self._read_file(clean))
        except Exception as exc:  # noqa: BLE001 - surface the reason to the model
            return _compact({"error": str(exc)[:300], "path": clean})

        self.files_read.append(clean)
        lines = content.split("\n")
        target = self._error_lines.get(clean)
        first = 1
        payload: dict[str, object] = {"path": clean}
        if target and len(lines) > WINDOWED_FILE_LINES:
            first = max(1, min(target, len(lines)) - READ_WINDOW_LINES)
            last = min(len(lines), first + 2 * READ_WINDOW_LINES)
            lines = lines[first - 1 : last]
            payload["window"] = (
                f"lines {first}-{last} of {len(content.splitlines())}; "
                f"the log points at line {target}"
            )
        numbered = "\n".join(
            f"{index:>4} | {line}" for index, line in enumerate(lines, start=first)
        )
        payload["content"] = numbered[: MAX_TOOL_RESULT_CHARS - 250]
        return _compact(payload)

    def search_repository(self, query: str) -> str:
        """Find files whose path contains ``query`` (not a full-text search).

        Args:
            query: Part of a filename or path, for example ``pricing`` or ``tests/test_order``.
        """
        self._note("search_repository", query)
        if repeat := self._repeat_error("search_repository", query):
            return repeat
        try:
            matches = self._search_files(query.strip(), 8)
        except Exception as exc:  # noqa: BLE001
            return _compact({"error": str(exc)[:300]})
        if not matches:
            # The model reads this as a failed full-text search and retries variants,
            # which spends its turns. Say what the tool does instead.
            return _compact({
                "query": query,
                "matches": [],
                "hint": ("this searches file paths only, not file contents; open the file "
                         "named in the log with read_repository_file"),
            })
        return _compact({"query": query, "matches": matches})

    def draft_patch(self, unified_diff: str, explanation: str = "") -> str:
        """Submit a unified diff for the fix. The diff is validated before anything runs.

        Args:
            unified_diff: A standard unified diff with ``---``/``+++`` headers and ``@@`` hunks.
            explanation: One or two sentences on what the change does and why.
        """
        self._note("draft_patch", f"{len(unified_diff)} chars")
        guard = validate_patch(
            unified_diff,
            max_lines=self.settings.max_patch_lines,
            allow_test_skips=False,
            allow_test_edits=getattr(self.settings, "allow_test_edits", False),
        )
        self.guard = guard

        if not guard.ok:
            self.patch = None
            return _compact({"accepted": False, "violations": guard.violations,
                             "warnings": guard.warnings})

        # Strip only line breaks, never trailing whitespace: a unified diff encodes a
        # blank context line as a single space, and str.strip() would delete those lines
        # from the end of a hunk and break the line counts declared in its header.
        normalised = unified_diff.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        self.patch = PatchProposal(
            unified_diff=redact(normalised) + "\n",
            explanation=explanation.strip(),
            files_touched=guard.files,
        )
        return _compact(
            {
                "accepted": True,
                "files": guard.files,
                "lines_changed": guard.added_lines + guard.removed_lines,
                "warnings": guard.warnings,
                "next": "call verify_patch to run the suite with this patch applied",
            }
        )

    def verify_patch(self) -> str:
        """Apply the current patch in the sandbox and run the test command.

        Runs the full suite in an ephemeral, network-isolated environment. Returns the
        exit code, the failing tests and a trimmed tail of the output.
        """
        if self.patch is None:
            return _compact({"error": "no patch has been accepted yet; call draft_patch first"})
        if self.verify_attempts >= self.settings.max_verify_attempts:
            raise ToolBudgetExceeded(
                f"verification budget exhausted ({self.settings.max_verify_attempts} attempts)"
            )

        self.verify_attempts += 1
        self._note("verify_patch", f"attempt {self.verify_attempts}")

        # Prove the failure exists before believing a patch fixes it. A suite that is
        # already green here (a flaky test, a missing service, a different runner) can
        # be turned green by any patch at all, including one that changes a docstring.
        if self._baseline_green():
            return _compact(
                {
                    "passed": False,
                    "baseline_passed": True,
                    "reason": (
                        "the suite already passes in a clean checkout without any patch, so "
                        "this failure does not reproduce in the sandbox (flaky test, missing "
                        "service or credential, or a runner-specific environment). Do not "
                        "propose a patch: explain the likely cause instead."
                    ),
                }
            )

        try:
            workspace = self._workspace_provider()
            result = self._sandbox.verify(
                workspace,
                self.patch.unified_diff,
                self.settings.test_command,
            )
        except Exception as exc:  # noqa: BLE001 - report the environment problem honestly
            self._note("verify_patch", f"error: {exc}")
            return _compact({"error": f"verification could not run: {exc}"[:400]})

        self.verification = result
        return _compact(
            {
                "passed": result.passed,
                "exit_code": result.exit_code,
                "runner": result.runner,
                "timed_out": result.timed_out,
                "install_failed": result.install_failed,
                "failing_tests": result.failing_tests[:12],
                "output_tail": result.output_excerpt[-2_500:],
            }
        )

    # -- helpers -----------------------------------------------------------

    def _baseline_green(self) -> bool:
        """Run the unpatched suite once and report whether it already passes."""
        if not getattr(self.settings, "baseline_check", True):
            return False
        if not self._baseline_done:
            self._baseline_done = True
            try:
                self.baseline = self._sandbox.verify(
                    self._workspace_provider(), None, self.settings.test_command
                )
                self._note("baseline", "passed" if self.baseline.passed else "failing")
            except Exception as exc:  # noqa: BLE001 - an unprovable baseline is not "green"
                self._note("baseline", f"error: {exc}")
                self.baseline = None
        return bool(self.baseline and self.baseline.passed)

    def _note(self, tool: str, detail: str) -> None:
        self.audit.append(f"{tool}({detail})" if detail else tool)

    def _repeat_error(self, tool: str, argument: str) -> str | None:
        """Refuse an exact repeat and tell the model to use the result it has.

        A free model that cannot find what it wants calls the same tool again with
        the same argument until its turn budget is gone. Nothing in the workspace
        changes during a run, so the second answer would be the first one again.
        """
        key = f"{tool}:{argument}"
        if key not in self._seen:
            self._seen.add(key)
            return None
        return _compact({
            "unchanged": True,
            "note": ("the same call was made before and the result is unchanged. Use the "
                     "result you already have; draft a patch, or read a different file."),
        })

    def as_tools(self) -> list[Callable[..., str]]:
        """Ordered tool list handed to the model."""
        return [
            self.fetch_failed_logs,
            self.list_changed_files,
            self.read_repository_file,
            self.search_repository,
            self.draft_patch,
            self.verify_patch,
        ]
