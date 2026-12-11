"""Secrets must not travel: not into reports, not into the sandbox.

Two places where a token could escape this process:

* the tail of a suite's stdout, which a failing test may fill with ``os.environ``;
* the environment handed to the container that runs that suite.
"""

from __future__ import annotations

from pathlib import Path

from ci_triage.config import Settings
from ci_triage.diagnoser import ReplayDiagnoser
from ci_triage.models import TriageStatus, VerificationResult
from ci_triage.sandbox import DockerSandbox, LocalSandbox
from ci_triage.triage import TriageService

TOKEN = "ghp_FAKE0000FAKE0000FAKE0000FAKE0000FAKE"


class LeakingSandbox:
    """A sandbox whose suite prints a token, the way a careless test would."""

    name = "leaking"

    def verify(self, workspace: Path, patch: str | None, test_command: str | None) -> VerificationResult:
        if patch is None:
            return VerificationResult(
                passed=False, exit_code=1, runner=self.name, output_excerpt="baseline is red"
            )
        return VerificationResult(
            passed=True,
            exit_code=0,
            runner=self.name,
            output_excerpt=f"env dump: GITHUB_TOKEN={TOKEN}",
            install_excerpt=f"warning: using {TOKEN}",
            failing_tests=[f"tests/test_leak.py::{TOKEN}"],
        )


def test_a_token_in_suite_output_never_reaches_the_report(gateway, tmp_path: Path) -> None:
    repo, run_id = "acme/pricing-service", 4821
    recorded = gateway.recorded_run(repo, run_id)
    settings = Settings(
        sandbox_mode="local",
        report_dir=str(tmp_path / "reports"),
        test_command="python -m pytest -q",
    )
    service = TriageService(
        settings,
        gateway,
        sandbox=LeakingSandbox(),
        diagnoser=ReplayDiagnoser(
            gateway.patch_for(repo, run_id), target_file=recorded.patch_target
        ),
        archive=True,
    )

    report = service.run(repo, run_id)

    assert report.status is TriageStatus.VERIFIED
    assert report.comment_posted is True, "the comment is the path that leaves the process"
    assert TOKEN not in report.report_markdown
    assert TOKEN not in report.model_dump_json()
    assert TOKEN not in report.verification.output_excerpt
    assert TOKEN not in report.verification.install_excerpt

    archived = sorted((tmp_path / "reports").glob("*.json"))
    assert archived, "the run should have been archived"
    assert TOKEN not in archived[0].read_text(encoding="utf-8")
    assert TOKEN not in archived[0].with_suffix(".md").read_text(encoding="utf-8")


def test_sandbox_environments_never_inherit_host_secrets(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_thisMustNotLeak1234567890abcd")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-thisMustNotLeak1234567890")
    monkeypatch.setenv("MY_DEPLOY_TOKEN", "alsoMustNotLeak1234567890")

    environments = [
        DockerSandbox()._environment("python", "/workspace/services/api"),
        DockerSandbox()._environment("node", "/workspace/services/api"),
        LocalSandbox()._env(tmp_path, tmp_path),
    ]

    for env in environments:
        joined = " ".join(f"{key}={value}" for key, value in env.items())
        assert "thisMustNotLeak" not in joined
        assert "alsoMustNotLeak" not in joined
        # Nothing outside the deliberate allowlist, so a new secret cannot ride along.
        assert set(env) <= {
            "HOME",
            "PATH",
            "PYTHONPATH",
            "PYTHONDONTWRITEBYTECODE",
            "PIP_DISABLE_PIP_VERSION_CHECK",
            "PIP_NO_INPUT",
            "PIP_USER",
            "CI",
            "TMPDIR",
            "LANG",
            "SYSTEMROOT",
            "SYSTEMDRIVE",
            "TEMP",
            "TMP",
            "COMSPEC",
            "PATHEXT",
        }, sorted(env)
