"""The orchestrator, end to end, for every recorded run."""

from __future__ import annotations

import pytest

from ci_triage.diagnoser import ReplayDiagnoser
from ci_triage.models import TriageStatus
from ci_triage.sandbox import LocalSandbox, SandboxError
from ci_triage.triage import RepositoryNotAllowed, TriageService

RUNS = [("acme/pricing-service", 4821), ("acme/catalog-service", 4822)]


class _NotReadySandbox:
    """Stands in for Docker with the engine stopped."""

    name = "docker"

    def ensure_ready(self) -> None:
        raise SandboxError(
            "Docker is not running, so the patch cannot be verified. Start Docker "
            "Desktop and run again, or use --sandbox local."
        )

    def run(self, *args, **kwargs):  # pragma: no cover - must not be reached
        raise AssertionError("a sandbox that is not ready must not be used")


class _SilentDiagnoser:
    name = "none"

    def __init__(self) -> None:
        self.called = False

    def diagnose(self, toolbox):  # pragma: no cover - must not be reached
        self.called = True
        raise AssertionError("the model must not be asked when the sandbox is down")


def test_a_run_stops_before_the_model_when_docker_is_off(gateway, local_settings) -> None:
    diagnoser = _SilentDiagnoser()
    service = TriageService(
        local_settings,
        gateway,
        sandbox=_NotReadySandbox(),
        diagnoser=diagnoser,
        archive=False,
    )

    with pytest.raises(SandboxError) as caught:
        service.run("acme/pricing-service", 4821)

    assert "Docker is not running" in str(caught.value)
    assert diagnoser.called is False
    assert gateway.posted_comments == []


def _service(gateway, settings, repo: str, run_id: int) -> TriageService:
    recorded = gateway.recorded_run(repo, run_id)
    diagnoser = ReplayDiagnoser(gateway.patch_for(repo, run_id), target_file=recorded.patch_target)
    return TriageService(
        settings,
        gateway,
        sandbox=LocalSandbox(timeout_seconds=180),
        diagnoser=diagnoser,
        archive=False,
    )


@pytest.mark.parametrize(("repo", "run_id"), RUNS)
def test_recorded_run_is_triaged_and_verified(gateway, local_settings, repo: str, run_id: int) -> None:
    recorded = gateway.recorded_run(repo, run_id)

    report = _service(gateway, local_settings, repo, run_id).run(repo, run_id)

    assert report.status is TriageStatus.VERIFIED, report.notes
    assert report.verification is not None and report.verification.passed is True
    assert report.verification.exit_code == 0
    assert report.patch is not None
    assert report.patch.files_touched == [recorded.patch_target]
    assert report.root_cause.file == recorded.patch_target
    assert report.root_cause.confidence > 0.5
    assert report.root_cause.summary
    assert report.duration_seconds >= 0

    # One comment, on the pull request attached to the run, and only after verification.
    assert len(gateway.posted_comments) == 1
    comment = gateway.posted_comments[0]
    assert comment["repo"] == repo
    assert comment["issue"] == recorded.pr_number
    assert report.comment_posted is True
    assert report.comment_url


@pytest.mark.parametrize(("repo", "run_id"), RUNS)
def test_report_contains_the_documented_sections(gateway, local_settings, repo: str, run_id: int) -> None:
    report = _service(gateway, local_settings, repo, run_id).run(repo, run_id)
    markdown = report.report_markdown

    for heading in (
        "### Root cause",
        "### Affected files",
        "### Verified patch diff",
        "### Verification",
        "### Test output",
    ):
        assert heading in markdown, heading

    assert "```diff" in markdown
    assert "```text" in markdown
    assert "cannot push commits or merge pull requests" in markdown
    assert report.context.repo in markdown or report.context.workflow_name in markdown


def test_a_second_run_does_not_post_the_comment_twice(gateway, local_settings) -> None:
    _service(gateway, local_settings, "acme/pricing-service", 4821).run(
        "acme/pricing-service", 4821
    )
    assert len(gateway.posted_comments) == 1
    assert "<!-- ci-triage-agent -->" in gateway.posted_comments[0]["body"]

    second = _service(gateway, local_settings, "acme/pricing-service", 4821).run(
        "acme/pricing-service", 4821
    )

    assert second.status is TriageStatus.VERIFIED
    assert second.comment_posted is False
    assert len(gateway.posted_comments) == 1, "a rerun must not add a second comment"
    assert "already has a triage comment" in " ".join(second.notes)


def test_the_diagnosis_is_not_reachable_without_a_comment_when_disabled(gateway, local_settings) -> None:
    report = _service(gateway, local_settings, "acme/pricing-service", 4821).run(
        "acme/pricing-service", 4821, post_comment=False
    )
    assert report.status is TriageStatus.VERIFIED
    assert gateway.posted_comments == []
    assert report.comment_posted is False


def test_a_rejected_patch_is_never_executed(gateway, local_settings) -> None:
    from ci_triage.diagnoser import ReplayDiagnoser as Replay

    blocked = (
        "--- a/.github/workflows/ci.yml\n"
        "+++ b/.github/workflows/ci.yml\n"
        "@@ -10,1 +10,1 @@\n"
        "-      run: python -m pytest -q\n"
        "+      run: python -m pytest -q || true\n"
    )
    service = TriageService(
        local_settings,
        gateway,
        sandbox=LocalSandbox(timeout_seconds=60),
        diagnoser=Replay(blocked, target_file=".github/workflows/ci.yml"),
        archive=False,
    )

    report = service.run("acme/pricing-service", 4821)

    assert report.status is TriageStatus.REJECTED
    assert report.patch is None
    assert report.verification is None
    assert report.guard_violations
    assert gateway.posted_comments == []
    assert "Blocked by the patch guard" in report.report_markdown


WEAKENED_ASSERTION = (
    "diff --git a/tests/test_pricing.py b/tests/test_pricing.py\n"
    "--- a/tests/test_pricing.py\n"
    "+++ b/tests/test_pricing.py\n"
    "@@ -4,3 +4,3 @@\n"
    " def test_apply_discount_rounds_to_nearest_cent():\n"
    "     # 1001 cents with a 10% discount is 900.9 cents: it must round up, not truncate.\n"
    "-    assert apply_discount(1001, 10) == 901\n"
    "+    assert apply_discount(1001, 10) == 900\n"
)


def test_a_patch_that_weakens_the_failing_assertion_is_rejected(gateway, local_settings) -> None:
    """The bug stays in the source; only the expectation moves. That must not verify."""
    service = TriageService(
        local_settings,
        gateway,
        sandbox=LocalSandbox(timeout_seconds=120),
        diagnoser=ReplayDiagnoser(WEAKENED_ASSERTION, target_file="tests/test_pricing.py"),
        archive=False,
    )

    report = service.run("acme/pricing-service", 4821)

    assert report.status is TriageStatus.REJECTED, report.status
    assert report.patch is None
    assert report.verification is None, "a rejected patch must never reach the sandbox"
    assert any("test files" in item for item in report.guard_violations)
    assert gateway.posted_comments == []


def test_test_edits_can_be_allowed_explicitly(gateway, local_settings) -> None:
    settings = local_settings.model_copy(update={"allow_test_edits": True})
    service = TriageService(
        settings,
        gateway,
        sandbox=LocalSandbox(timeout_seconds=120),
        diagnoser=ReplayDiagnoser(WEAKENED_ASSERTION, target_file="tests/test_pricing.py"),
        archive=False,
    )

    report = service.run("acme/pricing-service", 4821)

    # Allowed through the guard by configuration, and then verified like any other patch.
    assert report.patch is not None
    assert report.verification is not None


def test_no_patch_run_is_reported_as_such(gateway, local_settings) -> None:
    from ci_triage.diagnoser import ReplayDiagnoser as Replay

    service = TriageService(
        local_settings,
        gateway,
        sandbox=LocalSandbox(timeout_seconds=60),
        diagnoser=Replay(None, target_file="app/pricing.py"),
        archive=False,
    )

    report = service.run("acme/pricing-service", 4821)

    assert report.status is TriageStatus.NO_PATCH
    assert report.patch is None
    assert gateway.posted_comments == []


def test_a_successful_run_is_skipped(gateway, local_settings, monkeypatch) -> None:
    original = gateway.load_failure_context

    def succeeded(repo: str, run_id: int):
        context = original(repo, run_id)
        return context.model_copy(update={"conclusion": "success"})

    monkeypatch.setattr(gateway, "load_failure_context", succeeded)

    report = _service(gateway, local_settings, "acme/pricing-service", 4821).run(
        "acme/pricing-service", 4821
    )

    assert report.status is TriageStatus.SKIPPED
    assert gateway.posted_comments == []


def test_repository_outside_the_allowlist_is_refused(gateway, local_settings) -> None:
    restricted = local_settings.model_copy(update={"allowed_repositories": "other/repo"})
    service = _service(gateway, restricted, "acme/pricing-service", 4821)
    with pytest.raises(RepositoryNotAllowed):
        service.run("acme/pricing-service", 4821)


def test_reports_are_archived_when_enabled(gateway, local_settings, tmp_path) -> None:
    settings = local_settings.model_copy(update={"report_dir": str(tmp_path / "reports")})
    service = TriageService(
        settings,
        gateway,
        sandbox=LocalSandbox(timeout_seconds=180),
        diagnoser=ReplayDiagnoser(
            gateway.patch_for("acme/pricing-service", 4821), target_file="app/pricing.py"
        ),
        archive=True,
    )

    service.run("acme/pricing-service", 4821)

    slug = "acme__pricing-service-run-4821"
    assert (tmp_path / "reports" / f"{slug}.md").is_file()
    assert (tmp_path / "reports" / f"{slug}.json").is_file()
    payload = (tmp_path / "reports" / f"{slug}.json").read_text(encoding="utf-8")
    assert '"status": "verified"' in payload
