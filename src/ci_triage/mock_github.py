"""Fixture-backed gateway used by the demo, the CLI's offline mode and tests.

It implements exactly the same contract as :class:`~ci_triage.github_gateway.GitHubService`
but reads a recorded run from ``demo/fixtures`` instead of calling GitHub, so the
whole pipeline (log triage, guard, sandbox, report) can be exercised without a
token or a network connection. Comments are captured in memory.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .log_parser import trim_log
from .models import ChangedFile, FailureContext

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class RecordedRun:
    """One recorded workflow run from a fixtures directory."""

    repo: str
    run_id: int
    workflow_name: str
    branch: str
    head_sha: str
    pr_number: int | None
    pr_title: str | None
    failed_jobs: list[str] = field(default_factory=list)
    changed_files: list[ChangedFile] = field(default_factory=list)
    conclusion: str = "failure"
    log_file: str | None = None
    diff_file: str | None = None
    patch_file: str | None = None
    patch_target: str | None = None
    expected_failing_test: str | None = None
    title: str = ""


class FixtureGateway:
    """Serve recorded runs from ``fixtures.json`` and record posted comments."""

    name = "fixtures"

    def __init__(self, fixtures_dir: Path | str | None = None, root: Path | None = None) -> None:
        self.root = Path(root) if root else self._locate_root()
        self.fixtures_dir = Path(fixtures_dir) if fixtures_dir else self.root / "demo" / "fixtures"
        manifest_path = self.fixtures_dir / "fixtures.json"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"no fixtures manifest at {manifest_path}")
        self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.posted_comments: list[dict[str, str | int]] = []

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _locate_root() -> Path:
        """Find the demo assets in a checkout, or under the current directory.

        The package can be installed and imported from site-packages, where
        ``demo/`` does not exist; running the CLI from the repository keeps the
        recorded runs usable without an editable install.
        """
        for candidate in (PROJECT_ROOT, Path.cwd()):
            if (candidate / "demo" / "fixtures" / "fixtures.json").is_file():
                return candidate
        return PROJECT_ROOT

    def runs_for(self, repo: str) -> dict[str, dict]:
        repositories = self.manifest.get("repositories", {})
        if repo not in repositories:
            raise KeyError(f"repository {repo} is not present in the fixtures")
        return repositories[repo].get("runs", {})

    def repositories(self) -> list[str]:
        return sorted(self.manifest.get("repositories", {}))

    def recorded_run(self, repo: str, run_id: int) -> RecordedRun:
        runs = self.runs_for(repo)
        raw = runs.get(str(run_id))
        if raw is None:
            raise KeyError(f"run {run_id} is not recorded for {repo}")
        return RecordedRun(
            repo=repo,
            run_id=int(run_id),
            workflow_name=raw.get("workflow_name", "ci"),
            branch=raw.get("branch", "main"),
            head_sha=raw.get("head_sha", "0" * 40),
            pr_number=raw.get("pr_number"),
            pr_title=raw.get("pr_title"),
            failed_jobs=list(raw.get("failed_jobs", [])),
            changed_files=[ChangedFile(**item) for item in raw.get("changed_files", [])],
            conclusion=raw.get("conclusion", "failure"),
            log_file=raw.get("log_file"),
            diff_file=raw.get("diff_file"),
            patch_file=raw.get("patch_file"),
            patch_target=raw.get("patch_target"),
            expected_failing_test=raw.get("expected_failing_test"),
            title=raw.get("title", ""),
        )

    def _read(self, name: str | None) -> str:
        if not name:
            return ""
        path = self.fixtures_dir / name
        if not path.is_file():
            raise FileNotFoundError(f"fixture file missing: {path}")
        return path.read_text(encoding="utf-8")

    def workspace_path(self, repo: str) -> Path:
        entry = self.manifest.get("repositories", {}).get(repo, {})
        relative = entry.get("workspace", "demo/sample_repo")
        return (self.root / relative).resolve()

    def patch_for(self, repo: str, run_id: int) -> str | None:
        return self._read(self.recorded_run(repo, run_id).patch_file) or None

    # -- gateway contract --------------------------------------------------

    def load_failure_context(self, repo: str, run_id: int) -> FailureContext:
        run = self.recorded_run(repo, run_id)
        log = self._read(run.log_file)
        return FailureContext(
            repo=repo,
            run_id=run_id,
            workflow_name=run.workflow_name,
            conclusion=run.conclusion,
            branch=run.branch,
            head_sha=run.head_sha,
            html_url=f"https://github.com/{repo}/actions/runs/{run_id}",
            pr_number=run.pr_number,
            pr_title=run.pr_title,
            failed_jobs=run.failed_jobs,
            changed_files=run.changed_files,
            log_excerpt=trim_log(log, max_chars=12_000),
            diff=self._read(run.diff_file) or None,
        )

    def materialize_workspace(self, context: FailureContext) -> Path:
        source = self.workspace_path(context.repo)
        if not source.is_dir():
            raise FileNotFoundError(f"sample workspace missing: {source}")
        destination = Path(tempfile.mkdtemp(prefix="ci-triage-fixture-")) / source.name
        shutil.copytree(
            source,
            destination,
            ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".venv"),
        )
        return destination

    def read_file(self, repo: str, path: str, ref: str) -> str:
        workspace = self.workspace_path(repo)  # local sample repository
        target = (workspace / path).resolve()
        if workspace not in target.parents and target != workspace:
            raise FileNotFoundError(f"path escapes the sample repository: {path}")
        if not target.is_file():
            raise FileNotFoundError(path)
        return target.read_text(encoding="utf-8")

    def search_files(self, repo: str, ref: str, query: str, limit: int = 5) -> list[str]:
        workspace = self.workspace_path(repo)
        needle = query.lower().strip()
        if not needle:
            return []
        matches = [
            str(path.relative_to(workspace)).replace("\\", "/")
            for path in workspace.rglob("*")
            if path.is_file()
            and needle in path.name.lower()
            and ".git" not in path.parts
            and "__pycache__" not in path.parts
        ]
        matches.sort(key=lambda item: (item.count("/"), len(item)))
        return matches[:limit]

    def find_comment(self, repo: str, issue_number: int, marker: str) -> str | None:
        for index, comment in enumerate(self.posted_comments, start=1):
            if (
                comment["repo"] == repo
                and comment["issue"] == issue_number
                and marker in str(comment["body"])
            ):
                return f"https://github.com/{repo}/pull/{issue_number}#issuecomment-fixture-{index}"
        return None

    def post_comment(self, repo: str, issue_number: int, body: str) -> str:
        self.posted_comments.append({"repo": repo, "issue": issue_number, "body": body})
        return f"https://github.com/{repo}/pull/{issue_number}#issuecomment-fixture-{len(self.posted_comments)}"
