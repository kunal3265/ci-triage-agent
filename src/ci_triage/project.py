"""Work out how to install and test a repository.

Real projects rarely test with a bare ``pytest``: the suite first needs its
dependencies, and a JavaScript project needs npm at all. Assuming otherwise is
the difference between "works on the demo" and "reaches the test phase on a real
repository", so the sandbox asks this module instead of guessing.

Detection has three steps, in this order:

1. A ``.ci-triage.json`` file in the repository root (or in the project
   directory) wins. It can set ``install``, ``test`` and ``runtime``, because no
   heuristic covers every project.
2. Markers: ``requirements.txt``/``pyproject.toml`` for Python, ``package.json``
   for JavaScript.
3. If the root has no marker but exactly one subdirectory does, that
   subdirectory is the project. Several candidates are ambiguous, and running
   the wrong suite is worse than running none.

The result is a :class:`ProjectProfile`: a runtime (which image to use), an
optional install command (run once, with network, before the patch is verified),
a test command and the directory both commands run in.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

PYTHON_RUNTIME = "python"
NODE_RUNTIME = "node"

PYTHON_TEST = "python -m pytest -q"
NODE_TEST = "npm test --silent"

CONFIG_FILE = ".ci-triage.json"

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

# Directories that are never the project itself.
SKIP_DIRS = {
    ".git",
    ".github",
    ".venv",
    "venv",
    "node_modules",
    "vendor",
    "dist",
    "build",
    "__pycache__",
    ".tox",
    ".mypy_cache",
    ".ruff_cache",
}

_UNSET = object()


@dataclass(frozen=True)
class ProjectProfile:
    """How to prepare and test one repository."""

    runtime: str = PYTHON_RUNTIME
    install_command: str | None = None
    test_command: str = PYTHON_TEST
    markers: tuple[str, ...] = field(default_factory=tuple)
    # Relative to the repository root, for example ``services/api``. Install and
    # test run here; empty means the root itself.
    directory: str = ""

    @property
    def language(self) -> str:
        return "javascript" if self.runtime == NODE_RUNTIME else "python"

    @property
    def needs_install(self) -> bool:
        return bool(self.install_command)


def _present(root: Path, names: tuple[str, ...]) -> list[str]:
    return [name for name in names if (root / name).exists()]


def _config(root: Path) -> dict:
    """Read ``.ci-triage.json``; an unreadable file is ignored, not fatal."""
    path = root / CONFIG_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _override(config: dict, key: str) -> object:
    """Return the configured value, ``None`` for an explicit opt-out, or unset."""
    if key not in config:
        return _UNSET
    value = config.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _has_markers(directory: Path) -> bool:
    return bool(_present(directory, PYTHON_MARKERS) or _present(directory, NODE_MARKERS))


def _project_candidates(root: Path) -> list[str]:
    """Directories below ``root`` that look like a project, one or two levels down."""
    found: list[str] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name in SKIP_DIRS:
            continue
        if _has_markers(child):
            found.append(child.name)
            continue
        for grandchild in sorted(child.iterdir()):
            if grandchild.is_dir() and grandchild.name not in SKIP_DIRS and _has_markers(grandchild):
                found.append(f"{child.name}/{grandchild.name}")
    return found


def _project_directory(root: Path) -> str:
    """Pick a single subdirectory that looks like the project, if there is one."""
    if not root.is_dir() or _has_markers(root):
        return ""
    candidates = _project_candidates(root)
    return candidates[0] if len(candidates) == 1 else ""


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
    directory = _project_directory(root)
    project = root / directory if directory else root

    config = _config(root) or _config(project)
    python_markers = _present(project, PYTHON_MARKERS)
    node_markers = _present(project, NODE_MARKERS)

    runtime = str(config.get("runtime") or "").strip().lower()
    if runtime not in {PYTHON_RUNTIME, NODE_RUNTIME}:
        runtime = PYTHON_RUNTIME if python_markers or not node_markers else NODE_RUNTIME

    if runtime == NODE_RUNTIME:
        install, test = _node_install(project), NODE_TEST
    else:
        install, test = _python_install(project), PYTHON_TEST

    configured_install = _override(config, "install")
    if configured_install is not _UNSET:
        install = configured_install
    configured_test = _override(config, "test")
    if configured_test is not _UNSET:
        test = configured_test

    markers = tuple(python_markers or node_markers)
    if not markers and config:
        markers = (CONFIG_FILE,)

    return ProjectProfile(
        runtime=runtime,
        install_command=install,
        test_command=test or PYTHON_TEST,
        markers=markers,
        directory=directory,
    )
