"""Markdown report used for the PR comment and the archived JSON/Markdown pair."""

from __future__ import annotations

from .models import TriageReport, TriageStatus

MAX_PATCH_DISPLAY_LINES = 200
MAX_OUTPUT_DISPLAY_LINES = 60

_STATUS_HEADLINE = {
    TriageStatus.VERIFIED: "Root cause identified and the fix was verified in a sandbox.",
    TriageStatus.UNVERIFIED: "Root cause identified, but the proposed fix did not pass the suite.",
    TriageStatus.NO_PATCH: "Root cause identified. No safe fix was proposed automatically.",
    TriageStatus.REJECTED: "A proposed fix was blocked by the patch safety guard.",
    TriageStatus.NOT_REPRODUCIBLE: (
        "The failure did not reproduce in a clean checkout, so no fix was proposed."
    ),
    TriageStatus.SKIPPED: "This run was not triaged.",
}


def _clip_block(text: str, max_lines: int) -> tuple[str, bool]:
    lines = text.rstrip("\n").split("\n")
    if len(lines) <= max_lines:
        return "\n".join(lines), False
    return "\n".join(lines[:max_lines]), True


def _format_duration(seconds: float) -> str:
    if seconds < 1:
        return f"{seconds * 1000:.0f} ms"
    return f"{seconds:.1f} s"


def build_report_markdown(report: TriageReport, *, guard_warnings: list[str] | None = None) -> str:
    """Render the triage report as the Markdown posted on the pull request."""
    context = report.context
    root = report.root_cause
    status = report.status

    lines: list[str] = []
    lines.append(f"## CI triage: `{context.workflow_name}` on `{context.branch}`")
    lines.append("")
    lines.append(f"**{_STATUS_HEADLINE.get(status, status.value)}**")
    lines.append("")
    lines.append(
        "| Run | Commit | Pull request | Confidence |\n"
        "| --- | --- | --- | --- |\n"
        f"| [{context.run_id}]({context.html_url or '#'}) | `{context.short_sha}` | "
        f"{f'#{context.pr_number}' if context.pr_number else 'n/a'} | {root.confidence:.0%} |"
    )
    lines.append("")

    lines.append("### Root cause")
    lines.append("")
    lines.append(root.summary.strip() or "Not determined.")
    lines.append("")
    meta_bits = [f"Category: `{root.category}`"]
    if root.file:
        location = f"`{root.file}`" + (f" line {root.line}" if root.line else "")
        meta_bits.append(f"Location: {location}")
    lines.append(" / ".join(meta_bits))
    if root.evidence:
        lines.append("")
        lines.append("Evidence from the log:")
        lines.append("")
        for item in root.evidence[:6]:
            lines.append(f"- `{item.strip()[:200]}`")
    lines.append("")

    lines.append("### Affected files")
    lines.append("")
    if context.changed_files:
        lines.append("| File | Change | + | - |\n| --- | --- | --- | --- |")
        for changed in context.changed_files[:15]:
            lines.append(
                f"| `{changed.filename}` | {changed.status} | {changed.additions} | {changed.deletions} |"
            )
        if len(context.changed_files) > 15:
            lines.append(f"| _and {len(context.changed_files) - 15} more_ | | | |")
    else:
        lines.append("No pull request file list was available for this run.")
    lines.append("")

    verified = bool(report.verification and report.verification.passed)
    lines.append("### Verified patch diff" if verified else "### Proposed patch diff")
    lines.append("")
    if report.patch:
        if report.patch.explanation:
            lines.append(report.patch.explanation.strip())
            lines.append("")
        body, clipped = _clip_block(report.patch.unified_diff, MAX_PATCH_DISPLAY_LINES)
        lines.append("```diff")
        lines.append(body)
        lines.append("```")
        if clipped:
            lines.append("")
            lines.append("_Patch truncated for readability._")
    else:
        lines.append("No patch was proposed for this run.")
    lines.append("")

    lines.append("### Verification")
    lines.append("")
    verification = report.verification
    if verification is not None and verification.install_failed:
        lines.append(
            f"Dependencies could not be installed in `{verification.runner}`, so the suite "
            f"never ran with this patch (exit code {verification.exit_code})."
        )
        if verification.install_excerpt.strip():
            body, clipped = _clip_block(verification.install_excerpt, MAX_OUTPUT_DISPLAY_LINES)
            lines.append("")
            lines.append("<details><summary>Install output</summary>")
            lines.append("")
            lines.append("```text")
            lines.append(body)
            lines.append("```")
            if clipped:
                lines.append("")
                lines.append("_Output truncated._")
            lines.append("")
            lines.append("</details>")
    elif report.baseline is not None and report.baseline.passed:
        lines.append(
            "The suite passed in a clean checkout without any patch, so the reported "
            "failure is flaky or environment-specific. Nothing was verified."
        )
    elif verification:
        if verification.passed:
            lines.append(
                f"Passed in `{verification.runner}`: exit code {verification.exit_code} in "
                f"{_format_duration(verification.duration_seconds)}."
            )
        elif verification.timed_out:
            lines.append(f"Timed out after {_format_duration(verification.duration_seconds)}.")
        else:
            lines.append(
                f"Failed in `{verification.runner}`: exit code {verification.exit_code} in "
                f"{_format_duration(verification.duration_seconds)}."
            )
        if report.baseline is not None and not report.baseline.passed:
            lines.append("")
            lines.append("The same suite failed without the patch, so the failure is reproducible.")
        if verification.failing_tests:
            lines.append("")
            lines.append("Still failing:")
            lines.append("")
            for test in verification.failing_tests[:10]:
                lines.append(f"- `{test}`")
    else:
        lines.append("Not executed.")
    lines.append("")

    lines.append("### Test output")
    lines.append("")
    if verification and verification.output_excerpt.strip():
        body, clipped = _clip_block(verification.output_excerpt, MAX_OUTPUT_DISPLAY_LINES)
        lines.append("```text")
        lines.append(body)
        lines.append("```")
        if clipped:
            lines.append("")
            lines.append("_Output truncated._")
    else:
        lines.append("No test output captured.")
    lines.append("")

    if report.guard_violations:
        lines.append("<details><summary>Blocked by the patch guard</summary>")
        lines.append("")
        for violation in report.guard_violations:
            lines.append(f"- {violation}")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    if guard_warnings:
        lines.append("<details><summary>Review notes</summary>")
        lines.append("")
        for warning in guard_warnings:
            lines.append(f"- {warning}")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    details = [
        f"job(s): {', '.join(context.failed_jobs) if context.failed_jobs else 'n/a'}",
        f"status: {status.value}",
        f"sandbox: {verification.runner if verification else 'not run'}",
        f"model: {report.model or 'n/a'}",
        f"tokens: {report.total_tokens}",
        f"estimated cost: ${report.estimated_cost_usd:.4f}",
        f"wall clock: {_format_duration(report.duration_seconds)}",
    ]
    lines.append("<details><summary>Run details</summary>")
    lines.append("")
    for item in details:
        lines.append(f"- {item}")
    if report.notes:
        lines.append("")
        for note in report.notes:
            lines.append(f"- {note}")
    lines.append("")
    lines.append("</details>")
    lines.append("")
    lines.append("---")
    lines.append(
        "_Automated triage comment from `ci-triage-agent`. It cannot push commits or merge pull "
        "requests; apply the patch yourself if it looks right._"
    )
    return "\n".join(lines).strip() + "\n"
