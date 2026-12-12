"""End-to-end triage orchestration.

One run does this and nothing else:

1. load the failing run (read only),
2. redact credentials out of the log and diff,
3. let the diagnoser drive the toolbox (read files, draft a patch, verify it),
4. decide the terminal status,
5. write the report, and post one comment only when the patch verified.
"""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path

from .config import Settings
from .diagnoser import Diagnosis, Diagnoser, LLMDiagnoser
from .github_gateway import GitHubGateway
from .models import FailureContext, RootCause, TriageReport, TriageStatus
from .redaction import redact
from .report import build_report_markdown
from .sandbox import Sandbox, build_sandbox
from .toolbox import TriageToolbox

TRIAGEABLE_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
# Invisible marker that makes the comment recognisable on a later run.
COMMENT_MARKER = "<!-- ci-triage-agent -->"


class RepositoryNotAllowed(PermissionError):
    """The repository is not in ALLOWED_REPOSITORIES."""


class TriageService:
    """Runs triage for one workflow run at a time."""

    def __init__(
        self,
        settings: Settings,
        gateway: GitHubGateway,
        *,
        sandbox: Sandbox | None = None,
        diagnoser: Diagnoser | None = None,
        archive: bool = True,
    ) -> None:
        self.settings = settings
        self.gateway = gateway
        self.sandbox = sandbox or build_sandbox(settings)
        self.diagnoser = diagnoser or LLMDiagnoser(settings)
        self.archive = archive

    def run(
        self,
        repo: str,
        run_id: int,
        *,
        post_comment: bool | None = None,
        diagnoser: Diagnoser | None = None,
    ) -> TriageReport:
        """Triage one workflow run and return the report."""
        started = time.perf_counter()

        if not self.settings.is_repository_allowed(repo):
            raise RepositoryNotAllowed(f"{repo} is not in ALLOWED_REPOSITORIES")

        context = self._redact(self.gateway.load_failure_context(repo, run_id))

        if context.conclusion not in TRIAGEABLE_CONCLUSIONS:
            report = TriageReport(
                context=context,
                root_cause=RootCause(summary=f"Run concluded with {context.conclusion}; nothing to fix."),
                status=TriageStatus.SKIPPED,
                duration_seconds=round(time.perf_counter() - started, 2),
            )
            report.report_markdown = build_report_markdown(report)
            return report

        # A sandbox that is not ready stops the run here. The alternative is to
        # find out after the model has read files and drafted a patch, which costs
        # model calls and ends in "could not verify".
        check = getattr(self.sandbox, "ensure_ready", None)
        if callable(check):
            check()

        temporary: list[Path] = []
        workspace_ready: dict[str, Path] = {}

        def workspace_provider() -> Path:
            if "path" not in workspace_ready:
                path = Path(self.gateway.materialize_workspace(context))
                workspace_ready["path"] = path
                temporary.append(path)
            return workspace_ready["path"]

        toolbox = TriageToolbox(
            context=context,
            settings=self.settings,
            read_file=lambda path: self.gateway.read_file(repo, path, context.head_sha or context.branch),
            search_files=lambda query, limit: self.gateway.search_files(
                repo, context.head_sha or context.branch, query, limit
            ),
            workspace_provider=workspace_provider,
            sandbox=self.sandbox,
        )

        active_diagnoser = diagnoser or self.diagnoser
        try:
            diagnosis = active_diagnoser.diagnose(toolbox)
        finally:
            for path in temporary:
                self._cleanup_workspace(path)

        report = self._assemble(context, diagnosis, toolbox, started)
        report.report_markdown = build_report_markdown(
            report,
            guard_warnings=toolbox.guard.warnings if toolbox.guard else None,
        )
        report.report_markdown = redact(report.report_markdown)

        if self.archive:
            self._archive(report)

        should_post = self.settings.post_comments if post_comment is None else post_comment
        if report.status is TriageStatus.VERIFIED and should_post and context.pr_number:
            existing = self._existing_comment(repo, context.pr_number, report)
            if existing:
                report.notes.append(f"this pull request already has a triage comment: {existing}")
            else:
                try:
                    body = f"{COMMENT_MARKER}\n{report.report_markdown}"
                    url = self.gateway.post_comment(repo, context.pr_number, body)
                    report.comment_posted = True
                    report.comment_url = url
                except Exception as exc:  # noqa: BLE001 - commenting must not fail the run
                    report.notes.append(f"comment could not be posted: {exc}")
        elif report.status is TriageStatus.VERIFIED and not context.pr_number:
            report.notes.append("no pull request was attached to this run; comment skipped")
        elif report.status is not TriageStatus.VERIFIED:
            report.notes.append("comment skipped: only verified patches are posted")

        return report

    # -- internals ---------------------------------------------------------

    def _existing_comment(self, repo: str, number: int, report: TriageReport) -> str | None:
        """Look for a comment from an earlier run; a failed lookup must not block."""
        try:
            return self.gateway.find_comment(repo, number, COMMENT_MARKER)
        except Exception as exc:  # noqa: BLE001 - read failure is not fatal
            report.notes.append(f"could not check for an earlier comment: {exc}")
            return None

    def _assemble(
        self,
        context: FailureContext,
        diagnosis: Diagnosis,
        toolbox: TriageToolbox,
        started: float,
    ) -> TriageReport:
        verdict = diagnosis.verdict
        root = RootCause(
            summary=redact(verdict.summary),
            file=verdict.suspected_file,
            line=verdict.suspected_line,
            category=verdict.category,
            confidence=verdict.confidence,
            evidence=[redact(item) for item in verdict.evidence],
        )

        guard = toolbox.guard
        baseline_green = toolbox.baseline is not None and toolbox.baseline.passed
        if toolbox.patch is not None and baseline_green:
            status = TriageStatus.NOT_REPRODUCIBLE
        elif guard is not None and not guard.ok and toolbox.patch is None:
            status = TriageStatus.REJECTED
        elif toolbox.patch is None:
            status = TriageStatus.NO_PATCH
        elif toolbox.verification is None:
            status = TriageStatus.UNVERIFIED
        elif toolbox.verification.passed:
            status = TriageStatus.VERIFIED
        else:
            status = TriageStatus.UNVERIFIED

        notes = list(diagnosis.notes)
        if baseline_green:
            notes.append(
                "the suite passed without the patch, so the failure is flaky or "
                "environment-specific; no fix was verified"
            )
        if toolbox.verification is not None and toolbox.verification.install_failed:
            notes.append(
                "dependencies could not be installed in the sandbox, so the suite never "
                "ran; set INSTALL_COMMAND or use a repository image"
            )
        if toolbox.patch is not None and toolbox.verification is None and not baseline_green:
            notes.append("patch was not verified in a sandbox; treat it as a suggestion only")
        if toolbox.verify_attempts and toolbox.verification and not toolbox.verification.passed:
            notes.append(f"verification attempted {toolbox.verify_attempts} time(s)")
        if toolbox.audit:
            notes.append("tools: " + ", ".join(toolbox.audit[:12]))

        return TriageReport(
            context=context,
            root_cause=root,
            patch=toolbox.patch,
            verification=self._redact_result(toolbox.verification),
            baseline=self._redact_result(toolbox.baseline),
            status=status,
            guard_violations=guard.violations if guard else [],
            model=diagnosis.model,
            total_tokens=diagnosis.input_tokens + diagnosis.output_tokens,
            estimated_cost_usd=diagnosis.cost_usd,
            duration_seconds=round(time.perf_counter() - started, 2),
            notes=notes,
        )

    @staticmethod
    def _redact_result(result):
        """Scrub the sandbox output before it can reach a file or a comment.

        ``report_markdown`` is redacted as a whole, but the archived JSON is built
        from the model, so a secret a failing test printed to stdout would still be
        written to ``reports/*.json`` without this.
        """
        if result is None:
            return None
        return result.model_copy(
            update={
                "output_excerpt": redact(result.output_excerpt),
                "install_excerpt": redact(result.install_excerpt),
                "failing_tests": [redact(item) for item in result.failing_tests],
            }
        )

    def _redact(self, context: FailureContext) -> FailureContext:
        return context.model_copy(
            update={
                "log_excerpt": redact(context.log_excerpt),
                "diff": redact(context.diff) if context.diff else None,
                "pr_title": redact(context.pr_title) if context.pr_title else context.pr_title,
            }
        )

    def _archive(self, report: TriageReport) -> None:
        directory = Path(self.settings.report_dir)
        directory.mkdir(parents=True, exist_ok=True)
        slug = report.context.repo.replace("/", "__")
        base = directory / f"{slug}-run-{report.context.run_id}"
        base.with_suffix(".md").write_text(report.report_markdown, encoding="utf-8")
        base.with_suffix(".json").write_text(report.model_dump_json(indent=2), encoding="utf-8")

    @staticmethod
    def _cleanup_workspace(path: Path) -> None:
        target = path
        parent = path.parent
        if parent.name.startswith("ci-triage-"):
            target = parent
        shutil.rmtree(target, ignore_errors=True)


def temporary_workspace(prefix: str = "ci-triage-") -> Path:
    """Create a scratch directory under the system temp root."""
    return Path(tempfile.mkdtemp(prefix=prefix))
