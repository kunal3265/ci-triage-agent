"""Ephemeral execution environments used to prove a patch works.

Two implementations share one contract:

``DockerSandbox``
    The supported mode. Dependencies are installed in a first container that has
    network access; the suite then runs against the patch in a second container
    with no network, a read-only root filesystem, all Linux capabilities dropped,
    a non-root user, memory/CPU/PID limits and a hard wall-clock timeout. Both
    containers share one throwaway volume, which is removed afterwards.

``LocalSandbox``
    The same two phases on the host, inside a temporary copy of the workspace. It
    exists so the demo and the test suite can run on a machine without a Docker
    daemon. It provides no isolation: treat it as running untrusted code.

Splitting install from verification is what makes the agent usable on a real
repository: almost every project needs its dependencies before pytest can even
collect a test, and the model's patch is only ever executed in the phase that has
no network.
"""

from __future__ import annotations

import io
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path
from typing import Protocol

from .diff_apply import PatchConflict, apply_unified_diff
from .log_parser import extract_failing_tests, trim_log
from .models import VerificationResult
from .project import NODE_RUNTIME, PYTHON_RUNTIME, detect

IGNORED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
                ".mypy_cache", ".ruff_cache", "dist", "build", ".idea", ".vscode"}

MAX_OUTPUT_CHARS = 8_000

CONTAINER_VENV = "/workspace/.venv"
CONTAINER_PATH_PYTHON = (
    f"{CONTAINER_VENV}/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"
)
CONTAINER_PATH_NODE = "/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"
# Docker Desktop on Windows serves the engine here; the SDK default pipe is absent.
DOCKER_DESKTOP_PIPE = "npipe:////./pipe/dockerDesktopLinuxEngine"


class SandboxError(RuntimeError):
    """The sandbox could not be prepared or executed."""


class Sandbox(Protocol):
    """Contract for patch verification backends."""

    name: str

    def verify(
        self, workspace: Path, patch: str | None, test_command: str | None
    ) -> VerificationResult:
        """Apply ``patch`` to a copy of ``workspace`` and run the suite.

        ``test_command`` overrides the command detected from the repository; when it
        is ``None`` the profile decides.
        """


def prepare_workspace(source: Path, destination: Path) -> Path:
    """Copy ``source`` into ``destination``, skipping VCS and cache directories."""
    source = Path(source)
    if not source.is_dir():
        raise SandboxError(f"workspace not found: {source}")

    def ignore(directory: str, names: list[str]) -> set[str]:
        return {name for name in names if name in IGNORED_DIRS}

    shutil.copytree(source, destination, ignore=ignore, dirs_exist_ok=True)
    return destination


def _excerpt(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = limit // 4
    return f"{text[:head]}\n[... {len(text) - limit} characters omitted ...]\n{text[-(limit - head):]}"


def _command_argv(command: str) -> list[str]:
    return shlex.split(command, posix=(os.name != "nt"))


def _interpreted(command: str, interpreter: str) -> list[str]:
    """Point a command that starts with ``python`` at the venv interpreter."""
    argv = _command_argv(command)
    if argv and argv[0] in {"python", "python3", "py"}:
        argv[0] = interpreter
    return argv


def _resolve_program(argv: list[str]) -> list[str]:
    """Point a bare program name at its Windows shim (``npm`` is ``npm.cmd``)."""
    if os.name != "nt" or not argv:
        return argv
    found = shutil.which(argv[0])
    return [found, *argv[1:]] if found else argv


def _venv_python(venv: Path) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _kill_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
            )
        else:
            os.killpg(os.getpgid(process.pid), 9)
    except Exception:  # noqa: BLE001 - best effort cleanup
        process.kill()


class LocalSandbox:
    """Run the suite in a temporary directory on the host machine."""

    name = "local-subprocess"

    def __init__(
        self,
        timeout_seconds: int = 300,
        *,
        install_command: str | None = None,
        install_timeout_seconds: int = 600,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.install_command = install_command
        self.install_timeout_seconds = install_timeout_seconds

    def _env(self, target: Path, work_root: Path) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(target),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(work_root),
            "TMPDIR": str(work_root),
            "LANG": "C.UTF-8",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INPUT": "1",
        }
        if os.name == "nt":
            for name in ("SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "COMSPEC", "PATHEXT"):
                if name in os.environ:
                    env[name] = os.environ[name]
        return env

    def _run(
        self, argv: list[str], cwd: Path, env: dict[str, str], timeout: int
    ) -> tuple[int | None, str, bool]:
        process = subprocess.Popen(  # noqa: S603 - argv is not shell-expanded
            _resolve_program(argv),
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            start_new_session=(os.name != "nt"),
        )
        timed_out = False
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(process)
            output, _ = process.communicate()
        return process.returncode, output or "", timed_out

    def verify(
        self, workspace: Path, patch: str | None, test_command: str | None
    ) -> VerificationResult:
        started = time.perf_counter()
        work_root = Path(tempfile.mkdtemp(prefix="ci-triage-"))
        try:
            target = work_root / "workspace"
            prepare_workspace(workspace, target)
            if patch:
                try:
                    apply_unified_diff(patch, target)
                except PatchConflict as exc:
                    return VerificationResult(
                        passed=False,
                        exit_code=None,
                        duration_seconds=time.perf_counter() - started,
                        runner=self.name,
                        output_excerpt=f"patch did not apply: {exc}",
                    )

            profile = detect(target)
            install_command = (
                self.install_command if self.install_command is not None else profile.install_command
            )
            command = test_command or profile.test_command
            # A monorepo can hold the project one level down, so commands run in
            # the directory detection found.
            project = target / profile.directory if profile.directory else target
            env = self._env(project, work_root)
            interpreter = sys.executable

            if install_command:
                # A private venv keeps the host interpreter clean and makes the test
                # command resolve to an environment that actually has the project's
                # dependencies. Creating one needs no network.
                if profile.runtime == PYTHON_RUNTIME:
                    venv_dir = work_root / "venv"
                    # --system-site-packages lets the suite keep using the pytest that
                    # is already installed for this interpreter, so the local mode still
                    # works without a package index.
                    code, output, timed_out = self._run(
                        [sys.executable, "-m", "venv", "--system-site-packages", str(venv_dir)],
                        project,
                        env,
                        180,
                    )
                    if code != 0 or timed_out:
                        return self._install_failure(started, code, output, timed_out)
                    interpreter = str(_venv_python(venv_dir))
                    env["PATH"] = os.pathsep.join(
                        [str(_venv_python(venv_dir).parent), env["PATH"]]
                    )
                code, output, timed_out = self._run(
                    _interpreted(install_command, interpreter),
                    project,
                    env,
                    self.install_timeout_seconds,
                )
                if code != 0 or timed_out:
                    return self._install_failure(started, code, output, timed_out)

            code, output, timed_out = self._run(
                _interpreted(command, interpreter), project, env, self.timeout_seconds
            )
            return VerificationResult(
                passed=(code == 0 and not timed_out),
                exit_code=code,
                duration_seconds=round(time.perf_counter() - started, 2),
                runner=self.name,
                failing_tests=extract_failing_tests(output) if code else [],
                output_excerpt=_excerpt(trim_log(output, max_chars=4000)),
                timed_out=timed_out,
            )
        finally:
            shutil.rmtree(work_root, ignore_errors=True)

    def _install_failure(
        self, started: float, code: int | None, output: str, timed_out: bool
    ) -> VerificationResult:
        note = "dependency installation timed out" if timed_out else "dependency installation failed"
        return VerificationResult(
            passed=False,
            exit_code=code,
            duration_seconds=round(time.perf_counter() - started, 2),
            runner=self.name,
            install_failed=True,
            output_excerpt=note,
            install_excerpt=_excerpt(trim_log(output, max_chars=4000)),
            timed_out=timed_out,
        )


class DockerSandbox:
    """Install once with network, then verify the patch without it."""

    name = "docker"

    def __init__(
        self,
        *,
        image: str = "ci-triage-sandbox:latest",
        node_image: str = "ci-triage-sandbox-node:latest",
        timeout_seconds: int = 300,
        install_timeout_seconds: int = 600,
        memory_limit: str = "1g",
        cpus: float = 1.0,
        pids_limit: int = 256,
        install_command: str | None = None,
        install_network: bool = True,
    ) -> None:
        self.image = image
        self.node_image = node_image
        self.timeout_seconds = timeout_seconds
        self.install_timeout_seconds = install_timeout_seconds
        self.memory_limit = memory_limit
        self.cpus = cpus
        self.pids_limit = pids_limit
        self.install_command = install_command
        self.install_network = install_network

    def _client(self):
        try:
            import docker  # imported lazily so the local mode needs no daemon
        except ImportError as exc:  # pragma: no cover
            raise SandboxError("the docker package is not installed") from exc

        # The first attempt covers Linux, DOCKER_HOST and any engine the SDK knows.
        endpoints = [None]
        if os.name == "nt" and not os.environ.get("DOCKER_HOST"):
            endpoints.append(DOCKER_DESKTOP_PIPE)

        error: Exception | None = None
        for endpoint in endpoints:
            try:
                client = (
                    docker.from_env()
                    if endpoint is None
                    else docker.DockerClient(base_url=endpoint)
                )
                client.ping()
                return client
            except Exception as exc:  # noqa: BLE001 - docker raises many types
                error = exc
        raise SandboxError(f"Docker daemon is not reachable: {error}") from error

    def ensure_ready(self) -> None:
        """Check the daemon now, before the model is asked anything.

        Docker Desktop stops its engine when it idles. A run that finds out later
        has already spent model turns and can only report that it could not verify.
        """
        try:
            import docker  # noqa: F401 - imported here so local mode needs no package
        except ImportError as error:  # pragma: no cover
            raise SandboxError(
                "the docker package is not installed. Install it with: pip install docker"
            ) from error
        try:
            self._client()
        except SandboxError as error:
            raise SandboxError(
                "Docker is not running, so the patch cannot be verified. Start Docker "
                "Desktop and run again, or use --sandbox local."
            ) from error

    @staticmethod
    def _tar_info(info: tarfile.TarInfo) -> tarfile.TarInfo:
        """Hand the checkout to the sandbox user, which is what the install needs."""
        info.uid = 1000
        info.gid = 1000
        info.uname = ""
        info.gname = ""
        info.mode = 0o755 if (info.isdir() or info.mode & 0o111) else 0o644
        return info

    def _archive(self, directory: Path) -> bytes:
        """Pack the checkout for the shared volume.

        Names are relative to the volume root, because the archive is extracted
        into ``/workspace``: the root filesystem is read-only, so that volume is
        the only place a file can be written.
        """
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for path in sorted(directory.rglob("*")):
                relative = path.relative_to(directory)
                if any(part in IGNORED_DIRS for part in relative.parts):
                    continue
                # recursive=False: the loop already visits every child, and the
                # default would add each subtree again under every parent.
                archive.add(
                    path, arcname=str(relative), recursive=False, filter=self._tar_info
                )
        buffer.seek(0)
        return buffer.read()

    def _limits(self) -> dict:
        """Flags applied to every container this sandbox starts."""
        return {
            "user": "1000:1000",
            "mem_limit": self.memory_limit,
            "memswap_limit": self.memory_limit,
            "nano_cpus": int(self.cpus * 1_000_000_000),
            "pids_limit": self.pids_limit,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "read_only": True,
            "tmpfs": {"/tmp": "rw,size=512m,mode=1777"},
        }

    def _environment(self, runtime: str, project_dir: str) -> dict[str, str]:
        if runtime == NODE_RUNTIME:
            return {"HOME": "/tmp", "CI": "true", "PATH": CONTAINER_PATH_NODE}
        return {
            "HOME": "/tmp",
            "PATH": CONTAINER_PATH_PYTHON,
            "PYTHONPATH": project_dir,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INPUT": "1",
            # A read-only system directory makes pip fall back to a user install
            # under $HOME, which the next container cannot see. Fail instead.
            "PIP_USER": "0",
        }

    def _install_steps(self, runtime: str, install_command: str | None) -> list[str]:
        if not install_command:
            return []
        if runtime == NODE_RUNTIME:
            return [install_command]
        # The venv lives in the shared volume, so the test container sees it. The
        # second step is explicit because PATH resolves `python` to the system
        # interpreter until the venv exists.
        # --system-site-packages keeps the pytest baked into the image visible while
        # project dependencies install into the venv (a pinned pytest in the project
        # still shadows it, because venv site-packages come first).
        return [
            f"python -m venv --system-site-packages {CONTAINER_VENV}",
            f"{CONTAINER_VENV}/bin/python -m pip install -q --upgrade pip setuptools wheel",
            install_command,
        ]

    def _exec(
        self, container, command: str, environment: dict[str, str], workdir: str | None = None
    ) -> tuple[int | None, str]:
        # coreutils' timeout keeps a hanging `npm install` from blocking the run;
        # exit code 124 means it fired.
        wrapped = f"timeout {self.install_timeout_seconds} /bin/sh -c {shlex.quote(command)}"
        # Not `-l`: a login shell sources /etc/profile, which replaces PATH and
        # drops the venv, so pip installs to the wrong interpreter.
        result = container.exec_run(
            ["/bin/sh", "-c", wrapped], environment=environment, workdir=workdir
        )
        exit_code = getattr(result, "exit_code", None)
        output = getattr(result, "output", b"") or b""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        return exit_code, output

    def verify(
        self, workspace: Path, patch: str | None, test_command: str | None
    ) -> VerificationResult:
        started = time.perf_counter()
        client = self._client()
        work_root = Path(tempfile.mkdtemp(prefix="ci-triage-"))
        volume = None
        setup = None
        runner = None
        try:
            target = work_root / "workspace"
            prepare_workspace(workspace, target)
            if patch:
                try:
                    apply_unified_diff(patch, target)
                except PatchConflict as exc:
                    return VerificationResult(
                        passed=False,
                        exit_code=None,
                        duration_seconds=time.perf_counter() - started,
                        runner=self.name,
                        output_excerpt=f"patch did not apply: {exc}",
                    )

            profile = detect(target)
            install_command = (
                self.install_command if self.install_command is not None else profile.install_command
            )
            command = test_command or profile.test_command
            image = self.node_image if profile.runtime == NODE_RUNTIME else self.image
            try:
                client.images.get(image)
            except Exception as exc:  # noqa: BLE001
                raise SandboxError(
                    f"sandbox image {image!r} is missing; build it with "
                    f"`docker build -f Dockerfile.sandbox -t {image} .`"
                ) from exc

            project_dir = (
                f"/workspace/{profile.directory}" if profile.directory else "/workspace"
            )
            environment = self._environment(profile.runtime, project_dir)
            steps = self._install_steps(profile.runtime, install_command)

            # One throwaway volume carries the checkout (and the venv) from the
            # install phase into the network-isolated test phase.
            volume = client.volumes.create(
                name=f"ci-triage-{uuid.uuid4().hex[:12]}",
                labels={"app": "ci-triage-agent"},
            )
            mounts = {volume.name: {"bind": "/workspace", "mode": "rw"}}
            labels = {"app": "ci-triage-agent", "run": uuid.uuid4().hex[:12]}

            # Phase 1: dependencies. Network access is granted only when there is
            # something to install, and the patch is not in scope beyond being on
            # disk: no test is executed here.
            setup = client.containers.create(
                image,
                command=["sleep", "900"],
                # The checkout is not in the volume yet, so the container starts at
                # the one directory the image always has. The copy and the install
                # command both use the project directory itself.
                working_dir="/workspace",
                network_disabled=not (steps and self.install_network),
                volumes=mounts,
                environment=environment,
                labels=labels,
                **self._limits(),
            )
            # The container must be running before the copy: only then is the
            # volume mounted at /workspace, and a stopped container would send the
            # files to the read-only root filesystem instead.
            setup.start()
            setup.put_archive("/workspace", self._archive(target))
            if steps:
                code, output = self._exec(
                    setup, " && ".join(steps), environment, workdir=project_dir
                )
                if code != 0:
                    note = (
                        "dependency installation timed out"
                        if code == 124
                        else "dependency installation failed"
                    )
                    return VerificationResult(
                        passed=False,
                        exit_code=code,
                        duration_seconds=round(time.perf_counter() - started, 2),
                        runner=self.name,
                        install_failed=True,
                        output_excerpt=note,
                        install_excerpt=_excerpt(trim_log(output, max_chars=4000)),
                        timed_out=code == 124,
                    )

            # Phase 2: the suite, with the patch applied and no network at all.
            runner = client.containers.create(
                image,
                command=["/bin/sh", "-c", command],
                working_dir=project_dir,
                network_disabled=True,
                volumes=mounts,
                environment=environment,
                labels=labels,
                **self._limits(),
            )
            runner.start()

            timed_out = False
            try:
                exit_code = runner.wait(timeout=self.timeout_seconds)["StatusCode"]
            except Exception:  # noqa: BLE001 - docker raises ReadTimeout on wait
                timed_out = True
                try:
                    runner.kill()
                except Exception:  # noqa: BLE001
                    pass
                exit_code = None

            output = runner.logs(stdout=True, stderr=True).decode("utf-8", "replace")
            return VerificationResult(
                passed=(exit_code == 0 and not timed_out),
                exit_code=exit_code,
                duration_seconds=round(time.perf_counter() - started, 2),
                runner=self.name,
                failing_tests=extract_failing_tests(output) if exit_code else [],
                output_excerpt=_excerpt(trim_log(output, max_chars=4000)),
                timed_out=timed_out,
            )
        finally:
            for container in (runner, setup):
                if container is not None:
                    try:
                        container.remove(force=True)
                    except Exception:  # noqa: BLE001
                        pass
            if volume is not None:
                try:
                    volume.remove(force=True)
                except Exception:  # noqa: BLE001
                    pass
            shutil.rmtree(work_root, ignore_errors=True)


def build_sandbox(settings) -> Sandbox:
    """Create the sandbox selected by ``SANDBOX_MODE``."""
    if settings.sandbox_mode == "local":
        return LocalSandbox(
            timeout_seconds=settings.sandbox_timeout_seconds,
            install_command=settings.install_command,
            install_timeout_seconds=settings.install_timeout_seconds,
        )
    return DockerSandbox(
        image=settings.sandbox_image,
        node_image=settings.sandbox_node_image,
        timeout_seconds=settings.sandbox_timeout_seconds,
        install_timeout_seconds=settings.install_timeout_seconds,
        memory_limit=settings.sandbox_memory_limit,
        cpus=settings.sandbox_cpus,
        install_command=settings.install_command,
        install_network=settings.sandbox_install_network,
    )


def python_executable() -> str:
    """Interpreter used by tooling and tests on this host."""
    return sys.executable
