"""Shared fixtures.

The sample repositories under ``demo/`` are the only test doubles for the code
host: they are copied into a scratch directory by ``FixtureGateway`` exactly the
way a real checkout would be, so the sandbox, the diff applier and the report
writer all run against real files and a real pytest process.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:  # importable even without an install
    sys.path.insert(0, str(SRC))

from ci_triage.config import Settings  # noqa: E402
from ci_triage.mock_github import FixtureGateway  # noqa: E402


@pytest.fixture(scope="session")
def project_root() -> Path:
    return PROJECT_ROOT


@pytest.fixture(scope="session")
def sample_repo(project_root: Path) -> Path:
    """Repository whose pricing test is the one that fails in run 4821."""
    return project_root / "demo" / "sample_repo"


@pytest.fixture(scope="session")
def pagination_repo(project_root: Path) -> Path:
    """Repository whose pagination tests fail in run 4822."""
    return project_root / "demo" / "sample_repo_pagination"


@pytest.fixture
def fixtures_dir(project_root: Path) -> Path:
    return project_root / "demo" / "fixtures"


@pytest.fixture
def gateway(project_root: Path, fixtures_dir: Path) -> FixtureGateway:
    """Fixture-backed gateway; records comments instead of calling GitHub."""
    return FixtureGateway(fixtures_dir, root=project_root)


@pytest.fixture(scope="session")
def test_command() -> str:
    """Run pytest with the interpreter running this suite.

    The sandbox must use the same interpreter that has pytest installed. The path
    contains no spaces here, so it can be passed unquoted: ``shlex.split`` runs
    with ``posix=False`` on Windows and would keep quotes as part of the argument.
    """
    assert " " not in sys.executable, "this fixture assumes a space-free interpreter path"
    return f"{sys.executable} -m pytest -q"


@pytest.fixture
def local_settings(tmp_path: Path, test_command: str) -> Settings:
    """Settings that use the local sandbox and write reports into tmp_path."""
    return Settings(
        sandbox_mode="local",
        sandbox_timeout_seconds=180,
        test_command=test_command,
        report_dir=str(tmp_path / "reports"),
        post_comments=True,
    )
