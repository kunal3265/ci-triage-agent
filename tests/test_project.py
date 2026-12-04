"""Repository detection: install and test commands are derived, not assumed."""

from __future__ import annotations

from pathlib import Path

from ci_triage.project import NODE_RUNTIME, PYTHON_RUNTIME, detect


def write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def test_a_python_project_installs_requirements_then_itself(tmp_path: Path) -> None:
    root = write(tmp_path / "repo", {"requirements.txt": "flask\n", "pyproject.toml": "[project]\nname='x'\n"})

    profile = detect(root)

    assert profile.runtime == PYTHON_RUNTIME
    assert profile.install_command == (
        "python -m pip install -r requirements.txt && python -m pip install -e ."
    )
    assert profile.test_command == "python -m pytest -q"


def test_a_python_project_with_only_a_pyproject_installs_itself(tmp_path: Path) -> None:
    root = write(tmp_path / "repo", {"pyproject.toml": "[project]\nname='x'\n"})

    assert detect(root).install_command == "python -m pip install -e ."


def test_a_project_with_no_manifest_needs_no_install(sample_repo: Path) -> None:
    profile = detect(sample_repo)

    assert profile.runtime == PYTHON_RUNTIME
    assert profile.install_command is None
    assert profile.needs_install is False
    assert profile.test_command == "python -m pytest -q"


def test_a_node_project_with_a_lockfile_uses_npm_ci(tmp_path: Path) -> None:
    root = write(tmp_path / "repo", {"package.json": "{}", "package-lock.json": "{}"})

    profile = detect(root)

    assert profile.runtime == NODE_RUNTIME
    assert profile.language == "javascript"
    assert profile.install_command == "npm ci"
    assert profile.test_command == "npm test --silent"


def test_a_node_project_without_a_lockfile_uses_npm_install(tmp_path: Path) -> None:
    root = write(tmp_path / "repo", {"package.json": "{}"})

    assert detect(root).install_command == "npm install"


def test_a_python_service_with_a_javascript_frontend_is_treated_as_python(tmp_path: Path) -> None:
    root = write(
        tmp_path / "repo",
        {"package.json": "{}", "requirements.txt": "fastapi\n", "app/__init__.py": ""},
    )

    profile = detect(root)

    assert profile.runtime == PYTHON_RUNTIME
    assert profile.install_command == "python -m pip install -r requirements.txt"


def test_an_unrecognisable_repository_falls_back_to_pytest(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()

    profile = detect(root)

    assert profile.runtime == PYTHON_RUNTIME
    assert profile.install_command is None
    assert profile.test_command == "python -m pytest -q"
