"""Domain models shared by the webhook, CLI, agent tools and report writer."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class TriageStatus(str, Enum):
    """Terminal state of one triage run."""

    VERIFIED = "verified"
    """A patch was produced and the test suite passed with it applied."""

    UNVERIFIED = "unverified"
    """A patch was produced but the tests still failed."""

    NO_PATCH = "no_patch"
    """The root cause was identified but no safe patch was proposed."""

    REJECTED = "rejected"
    """A proposed patch failed the safety guard and was never executed."""

    NOT_REPRODUCIBLE = "not_reproducible"
    """The suite already passed without a patch, so there was no failure to fix."""

    SKIPPED = "skipped"
    """The event did not describe a triageable failure."""


class ChangedFile(BaseModel):
    """One file touched by the failing pull request."""

    model_config = ConfigDict(extra="ignore")

    filename: str
    status: str = "modified"
    additions: int = 0
    deletions: int = 0


class FailureContext(BaseModel):
    """Everything known about a failed workflow run before diagnosis starts."""

    model_config = ConfigDict(extra="ignore")

    repo: str
    run_id: int
    workflow_name: str = "unknown"
    conclusion: str = "failure"
    branch: str = ""
    head_sha: str = ""
    html_url: str | None = None
    pr_number: int | None = None
    pr_title: str | None = None
    failed_jobs: list[str] = Field(default_factory=list)
    changed_files: list[ChangedFile] = Field(default_factory=list)
    log_excerpt: str = ""
    diff: str | None = None

    @property
    def short_sha(self) -> str:
        return self.head_sha[:7] if self.head_sha else "unknown"


class RootCause(BaseModel):
    """The agent's diagnosis."""

    model_config = ConfigDict(extra="ignore")

    summary: str
    file: str | None = None
    line: int | None = None
    category: Literal[
        "test_failure",
        "logic_bug",
        "dependency",
        "configuration",
        "flaky_test",
        "infrastructure",
        "unknown",
    ] = "unknown"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list)


class PatchProposal(BaseModel):
    """A unified diff plus the reasoning behind it."""

    model_config = ConfigDict(extra="ignore")

    unified_diff: str
    explanation: str = ""
    files_touched: list[str] = Field(default_factory=list)


class VerificationResult(BaseModel):
    """Outcome of executing the test command with the patch applied."""

    model_config = ConfigDict(extra="ignore")

    passed: bool
    exit_code: int | None = None
    duration_seconds: float = 0.0
    runner: str = "unknown"
    failing_tests: list[str] = Field(default_factory=list)
    output_excerpt: str = ""
    timed_out: bool = False
    # Set when the run never reached the suite because dependencies could not be
    # installed; without this the report would claim the patch failed the tests.
    install_failed: bool = False
    install_excerpt: str = ""


class AgentVerdict(BaseModel):
    """Structured final answer produced by the agent."""

    model_config = ConfigDict(extra="ignore")

    summary: str
    suspected_file: str | None = None
    suspected_line: int | None = None
    category: Literal[
        "test_failure",
        "logic_bug",
        "dependency",
        "configuration",
        "flaky_test",
        "infrastructure",
        "unknown",
    ] = "unknown"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list)
    next_step: str = ""


class TriageReport(BaseModel):
    """Final artefact for one run; also the JSON shape written to ``reports/``."""

    model_config = ConfigDict(extra="ignore")

    context: FailureContext
    root_cause: RootCause
    patch: PatchProposal | None = None
    verification: VerificationResult | None = None
    # The unpatched suite, when it was run first to prove the failure reproduces.
    baseline: VerificationResult | None = None
    status: TriageStatus = TriageStatus.SKIPPED
    report_markdown: str = ""
    comment_posted: bool = False
    comment_url: str | None = None
    guard_violations: list[str] = Field(default_factory=list)
    model: str | None = None
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    duration_seconds: float = 0.0
    notes: list[str] = Field(default_factory=list)
