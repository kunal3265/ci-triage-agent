"""Work out how to install and test a repository.

Real projects rarely test with a bare ``pytest``: the suite first needs its
dependencies, and a JavaScript project needs npm at all. Assuming otherwise is
the difference between "works on the demo" and "reaches the test phase on a real
repository", so the sandbox asks this module instead of guessing.

The result is a :class:`ProjectProfile`: a runtime (which image to use), an
optional install command (run once, with network, before the patch is verified)
and a test command.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

PYTHON_RUNTIME = "python"
NODE_RUNTIME = "node"

PYTHON_TEST = "python -m pytest -q"
NODE_TEST = "npm test --silent"

# Ordered by specificity: a repository with both a pyproject and a package.json
# (a Python service with a JavaScript frontend) is treated as Python, because the
# Python suite is the one the workflow usually runs and the one we can execute
# with the prepared images.
PYTHON_MARKERS = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "pytest.ini",
    "tox.ini",
    "conftest.py",
)
NODE_MARKERS = ("package.json",)


@dataclass(frozen=True)
class ProjectProfile:
    """How to prepare and test one repository."""

    runtime: str = PYTHON_RUNTIME
    install_command: str | None = None
    test_command: str = PYTHON_TEST
    markers: tuple[str, ...] = field(default_factory=tuple)

    @property
    def language(self) -> str:
        return "javascript" if self.runtime == NODE_RUNTIME else "python"

    @property
    def needs_install(self) -> bool:
        return bool(self.install_command)


def _present(root: Path, names: tuple[str, ...]) -> list[str]:
    return [name for name in names if (root / name).exists()]


def _python_install(root: Path) -> str | None:
    steps: list[str] = []
    if (root / "requirements.txt").is_file():
        steps.append("python -m pip install -r requirements.txt")
    # An editable install of the project itself is what most Python projects do
    # before running the suite, and it also exposes the package to pytest.
    if (root / "pyproject.toml").is_file() or (root / "setup.py").is_file():
        steps.append("python -m pip install -e .")
    return " && ".join(steps) or None


def _node_install(root: Path) -> str | None:
    if not (root / "package.json").is_file():
        return None
    # A lockfile means the workflow almost certainly uses `npm ci`; without one,
    # npm install is the only option.
    if (root / "package-lock.json").is_file() or (root / "npm-shrinkwrap.json").is_file():
        return "npm ci"
    return "npm install"


def detect(root: Path) -> ProjectProfile:
    """Inspect ``root`` and return the commands needed to run its suite.

    Order matters: a repository carrying any Python marker is treated as a
    Python project, even when it also ships a ``package.json``.
    """
    root = Path(root)
    python_markers = _present(root, PYTHON_MARKERS)
    node_markers = _present(root, NODE_MARKERS)

    if python_markers:
        return ProjectProfile(
            runtime=PYTHON_RUNTIME,
            install_command=_python_install(root),
            test_command=PYTHON_TEST,
            markers=tuple(python_markers),
        )

    if node_markers:
        return ProjectProfile(
            runtime=NODE_RUNTIME,
            install_command=_node_install(root),
            test_command=NODE_TEST,
            markers=tuple(node_markers),
        )

    # Nothing recognisable: run pytest and let the failure explain itself, which
    # is what the tool did before detection existed.
    return ProjectProfile(runtime=PYTHON_RUNTIME, test_command=PYTHON_TEST)
