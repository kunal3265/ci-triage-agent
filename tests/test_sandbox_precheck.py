"""A stopped Docker engine is reported in one line, before any model call."""

from __future__ import annotations

import pytest

from ci_triage import cli
from ci_triage.sandbox import DockerSandbox, SandboxError
from ci_triage.triage import TriageService


def test_the_precheck_says_docker_is_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = DockerSandbox()

    def unreachable():
        raise SandboxError("Docker daemon is not reachable: pipe not found")

    monkeypatch.setattr(sandbox, "_client", unreachable)

    with pytest.raises(SandboxError) as caught:
        sandbox.ensure_ready()

    message = str(caught.value)
    assert message.startswith("Docker is not running")
    assert "Docker Desktop" in message
    assert "--sandbox local" in message


def test_the_precheck_passes_when_the_daemon_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = DockerSandbox()
    monkeypatch.setattr(sandbox, "_client", lambda: object())

    sandbox.ensure_ready()  # no exception


def test_the_cli_prints_one_line_and_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path
) -> None:
    def stop_before_the_model(self, repo, run_id, post_comment=None):  # noqa: ANN001
        raise SandboxError(
            "Docker is not running, so the patch cannot be verified. Start Docker "
            "Desktop and run again, or use --sandbox local."
        )

    monkeypatch.setattr(TriageService, "run", stop_before_the_model)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.chdir(tmp_path)

    code = cli.main(["--repo", "acme/pricing-service", "--run-id", "4821"])

    error = capsys.readouterr().err.strip()
    assert code == 2
    assert error.startswith("error: Docker is not running")
    assert len(error.splitlines()) == 1
