"""The Docker sandbox, driven through a fake daemon.

Every assertion here is about what is handed to the Docker API, because those
flags are the security boundary: dependencies install in one container that has
network access, and the suite runs with the patch in a second container that has
none. A fake client keeps these tests fast and independent of a daemon; the real
container path is exercised separately by the demo runs and the CI job.
"""

from __future__ import annotations

import io
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from ci_triage.sandbox import DockerSandbox, SandboxError

HARDENING = {
    "user": "1000:1000",
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges:true"],
    "read_only": True,
    "mem_limit": "1g",
    "memswap_limit": "1g",
    "pids_limit": 256,
    "nano_cpus": 1_000_000_000,
}


class FakeContainer:
    def __init__(self, *, exit_code: int = 0, logs: bytes = b"", raise_on_wait: bool = False) -> None:
        self.exit_code = exit_code
        self._logs = logs
        self.raise_on_wait = raise_on_wait
        self.started = False
        self.killed = False
        self.removed = False
        self.archive: bytes | None = None
        self.kwargs: dict | None = None
        self.command: list[str] | None = None
        self.exec_calls: list[dict] = []
        self._exec_results: list[tuple[int, bytes]] = []

    # -- setup by the test ------------------------------------------------
    def queue_exec(self, exit_code: int, output: bytes = b"") -> None:
        self._exec_results.append((exit_code, output))

    # -- docker API -------------------------------------------------------
    def put_archive(self, path: str, data: bytes) -> bool:
        self.archive = data
        # The root filesystem is read-only, so the volume is the only place a
        # file can be written.
        assert path == "/workspace"
        assert self.started, "the volume is only mounted once the container runs"
        return True

    def start(self) -> None:
        self.started = True

    def exec_run(self, command, environment=None, **kwargs):
        self.exec_calls.append(
            {
                "command": command,
                "environment": environment,
                "workdir": kwargs.get("workdir"),
            }
        )
        if self._exec_results:
            code, output = self._exec_results.pop(0)
        else:
            code, output = 0, b""
        return SimpleNamespace(exit_code=code, output=output)

    def wait(self, timeout: int | None = None) -> dict[str, int]:
        if self.raise_on_wait:
            raise TimeoutError("read timed out")
        return {"StatusCode": self.exit_code}

    def logs(self, stdout: bool = True, stderr: bool = True) -> bytes:
        return self._logs

    def kill(self) -> None:
        self.killed = True

    def remove(self, force: bool = False, v: bool = False) -> None:
        self.removed = True


class FakeVolume:
    def __init__(self, name: str) -> None:
        self.name = name
        self.removed = False

    def remove(self, force: bool = False) -> None:
        self.removed = True


class FakeVolumes:
    def __init__(self) -> None:
        self.created: list[FakeVolume] = []

    def create(self, name: str | None = None, labels: dict | None = None) -> FakeVolume:
        volume = FakeVolume(name or f"vol{len(self.created)}")
        self.created.append(volume)
        return volume


class FakeImages:
    def __init__(self, exists: bool = True) -> None:
        self.exists = exists

    def get(self, name: str) -> object:
        if not self.exists:
            raise RuntimeError("no such image")
        return object()


class FakeContainers:
    def __init__(self, prepared: list[FakeContainer] | None = None) -> None:
        self.prepared = list(prepared or [])
        self.instances: list[FakeContainer] = []

    def create(self, image: str, **kwargs) -> FakeContainer:
        container = self.prepared.pop(0) if self.prepared else FakeContainer()
        container.kwargs = kwargs
        container.command = kwargs.get("command")
        self.instances.append(container)
        return container


class FakeClient:
    def __init__(self, prepared: list[FakeContainer] | None = None, *, image_exists: bool = True) -> None:
        self.containers = FakeContainers(prepared)
        self.volumes = FakeVolumes()
        self.images = FakeImages(image_exists)

    def ping(self) -> bool:
        return True


@pytest.fixture
def fake_docker(monkeypatch):
    """Install a fake ``docker.from_env`` and return a factory for the client."""
    import docker

    def install(
        prepared: list[FakeContainer] | None = None, *, image_exists: bool = True
    ) -> FakeClient:
        client = FakeClient(prepared, image_exists=image_exists)
        monkeypatch.setattr(docker, "from_env", lambda: client)
        return client

    return install


def write_repo(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


PYTHON_REPO = {
    "requirements.txt": "pytest==8.3.4\n",
    "app/__init__.py": "",
    "app/core.py": "VALUE = 1\n",
    "tests/test_core.py": "from app.core import VALUE\n\n\ndef test_value():\n    assert VALUE == 1\n",
}


def test_dependencies_install_with_network_then_the_suite_runs_without(
    fake_docker, tmp_path: Path
) -> None:
    repo = write_repo(tmp_path / "repo", PYTHON_REPO)
    setup, runner = FakeContainer(), FakeContainer(logs=b"1 passed in 0.1s")
    client = fake_docker([setup, runner])

    result = DockerSandbox(image="ci-triage-sandbox:test", timeout_seconds=30).verify(
        repo, None, None
    )

    assert result.passed is True
    assert result.exit_code == 0
    assert result.runner == "docker"

    setup_kwargs, runner_kwargs = (container.kwargs for container in client.containers.instances)
    assert setup_kwargs["network_disabled"] is False, "installing needs an index"
    assert runner_kwargs["network_disabled"] is True, "the patch must run offline"
    for kwargs in (setup_kwargs, runner_kwargs):
        for key, value in HARDENING.items():
            assert kwargs[key] == value, key
        assert kwargs["working_dir"] == "/workspace"

    volume = client.volumes.created[0]
    assert setup_kwargs["volumes"] == {volume.name: {"bind": "/workspace", "mode": "rw"}}
    assert runner_kwargs["volumes"] == setup_kwargs["volumes"], "both phases must share one volume"
    assert volume.removed is True, "the workspace volume is removed afterwards"

    install = setup.exec_calls[0]["command"][-1]
    assert "venv --system-site-packages /workspace/.venv" in install
    assert "pip install -r requirements.txt" in install
    # The test command is detected, not hard-coded to this repository.
    assert runner_kwargs["command"][-1] == "python -m pytest -q"

    # A login shell (/bin/sh -l) sources /etc/profile, which replaces PATH with
    # the system one: pip then installs outside the venv and the suite runs
    # without the project's dependencies.
    assert setup.exec_calls[0]["command"][:2] == ["/bin/sh", "-c"]
    assert runner_kwargs["command"][:2] == ["/bin/sh", "-c"]

    assert setup.started and runner.started
    assert setup.removed and runner.removed
    assert setup.archive, "the checkout must be uploaded into the shared volume"


def test_a_node_repository_uses_the_node_image_and_npm(fake_docker, tmp_path: Path) -> None:
    repo = write_repo(
        tmp_path / "repo",
        {
            "package.json": '{"name": "x", "scripts": {"test": "jest"}}',
            "package-lock.json": "{}",
            "index.js": "module.exports = 1;\n",
        },
    )
    setup, runner = FakeContainer(), FakeContainer(logs=b"Tests: 1 passed")
    client = fake_docker([setup, runner])

    result = DockerSandbox(
        image="ci-triage-sandbox:test", node_image="ci-triage-node:test", timeout_seconds=30
    ).verify(repo, None, None)

    assert result.passed is True
    setup_kwargs, runner_kwargs = (container.kwargs for container in client.containers.instances)
    assert setup_kwargs["command"] == ["sleep", "900"], "the setup container just idles"
    assert "npm ci" in setup.exec_calls[0]["command"][-1]
    assert "venv" not in setup.exec_calls[0]["command"][-1], "Node needs no Python venv"
    assert runner_kwargs["command"][-1] == "npm test --silent"


def test_a_monorepo_installs_and_tests_in_its_project_directory(
    fake_docker, tmp_path: Path
) -> None:
    repo = write_repo(
        tmp_path / "repo", {"services/api/package.json": '{"name": "x", "scripts": {"test": "jest"}}'}
    )
    setup, runner = FakeContainer(), FakeContainer(logs=b"Tests: 1 passed")
    client = fake_docker([setup, runner])

    result = DockerSandbox(timeout_seconds=30).verify(repo, None, None)

    assert result.passed is True
    setup_kwargs, runner_kwargs = (container.kwargs for container in client.containers.instances)
    # The image has no project directory, so the setup container starts at the
    # volume root and the install command moves into the project itself.
    assert setup_kwargs["working_dir"] == "/workspace"
    assert setup.exec_calls[0]["workdir"] == "/workspace/services/api"
    assert runner_kwargs["working_dir"] == "/workspace/services/api"


def test_a_failing_install_stops_before_the_suite(fake_docker, tmp_path: Path) -> None:
    repo = write_repo(tmp_path / "repo", PYTHON_REPO)
    setup = FakeContainer()
    setup.queue_exec(1, b"ERROR: Could not find a version that satisfies the requirement xyz")
    client = fake_docker([setup])

    result = DockerSandbox(timeout_seconds=30).verify(repo, None, None)

    assert result.passed is False
    assert result.install_failed is True
    assert "dependency installation failed" in result.output_excerpt
    assert "Could not find a version" in result.install_excerpt
    assert len(client.containers.instances) == 1, "the suite must not run on a broken environment"
    assert client.volumes.created[0].removed is True


def test_the_patch_is_applied_before_the_archive_is_uploaded(
    fake_docker, sample_repo: Path, fixtures_dir: Path
) -> None:
    setup = FakeContainer()
    fake_docker([setup, FakeContainer()])
    patch = (fixtures_dir / "run_4821.patch").read_text(encoding="utf-8")

    DockerSandbox(timeout_seconds=30).verify(sample_repo, patch, "python -m pytest -q")

    assert setup.archive is not None
    with tarfile.open(fileobj=io.BytesIO(setup.archive), mode="r") as archive:
        member = archive.extractfile("app/pricing.py")
        assert member is not None
        content = member.read().decode()
    assert "return round(amount_cents" in content


def test_a_failing_container_run_is_reported(fake_docker, sample_repo: Path) -> None:
    runner = FakeContainer(
        exit_code=1,
        logs=b"FAILED tests/test_pricing.py::test_apply_discount_rounds_to_nearest_cent\n1 failed",
    )
    fake_docker([FakeContainer(), runner])

    result = DockerSandbox(timeout_seconds=30).verify(sample_repo, None, None)

    assert result.passed is False
    assert result.exit_code == 1
    assert "test_apply_discount_rounds_to_nearest_cent" in result.failing_tests[0]


def test_timeout_kills_and_removes_both_containers(fake_docker, sample_repo: Path) -> None:
    setup, runner = FakeContainer(), FakeContainer(raise_on_wait=True)
    client = fake_docker([setup, runner])

    result = DockerSandbox(timeout_seconds=5).verify(sample_repo, None, None)

    assert result.timed_out is True
    assert result.passed is False
    assert runner.killed is True
    assert runner.removed and setup.removed
    assert client.volumes.created[0].removed is True


def test_a_missing_image_is_reported_with_the_build_command(fake_docker, sample_repo: Path) -> None:
    client = fake_docker(image_exists=False)

    with pytest.raises(SandboxError, match="docker build"):
        DockerSandbox(image="missing:latest", timeout_seconds=30).verify(
            sample_repo, None, "python -m pytest -q"
        )

    assert client.containers.instances == []
    assert client.volumes.created == [], "nothing must be left behind when the image is missing"


def test_an_unreachable_daemon_raises_sandbox_error(monkeypatch, sample_repo: Path) -> None:
    import docker

    def refuse():
        raise RuntimeError("cannot connect to the Docker daemon")

    def refuse_client(*args, **kwargs):
        raise RuntimeError("cannot connect to the Docker daemon")

    # Both entry points are replaced: the Windows fallback opens the Docker Desktop
    # pipe directly, which would otherwise reach a real daemon on this machine.
    monkeypatch.setattr(docker, "from_env", refuse)
    monkeypatch.setattr(docker, "DockerClient", refuse_client)

    with pytest.raises(SandboxError, match="not reachable"):
        DockerSandbox().verify(sample_repo, None, None)
