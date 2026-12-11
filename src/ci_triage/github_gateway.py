"""GitHub access for triage runs.

The API surface is intentionally tiny and one-directional: read the failing run,
read files, and post one comment. There is no push, merge, branch or file-write
method anywhere in this class, so a prompt injection in a build log cannot make
the agent modify a repository. The only write is a PR comment, and the
orchestrator calls it once, after verification.
"""

from __future__ import annotations

import io
import time
import zipfile
from pathlib import Path
from typing import Protocol

import httpx

from .log_parser import trim_log
from .models import ChangedFile, FailureContext

MAX_FILE_BYTES = 200_000
API_VERSION = "2022-11-28"


class GitHubError(RuntimeError):
    """A GitHub API call failed."""


class GitHubGateway(Protocol):
    """Everything the triage pipeline needs from a code host."""

    name: str

    def load_failure_context(self, repo: str, run_id: int) -> FailureContext: ...

    def materialize_workspace(self, context: FailureContext) -> Path: ...

    def read_file(self, repo: str, path: str, ref: str) -> str: ...

    def search_files(self, repo: str, ref: str, query: str, limit: int = 5) -> list[str]: ...

    def find_comment(self, repo: str, issue_number: int, marker: str) -> str | None: ...

    def post_comment(self, repo: str, issue_number: int, body: str) -> str: ...


class GitHubService:
    """Real GitHub implementation (PyGithub for metadata, httpx for artifacts)."""

    name = "github"

    def __init__(self, token: str, api_url: str = "https://api.github.com") -> None:
        if not token:
            raise GitHubError("GITHUB_TOKEN is not set")
        self._token = token
        self.api_url = api_url.rstrip("/")
        self._repo_cache: dict[str, object] = {}
        self._tree_cache: dict[tuple[str, str], list[str]] = {}

    # -- internals ---------------------------------------------------------

    def _github(self):
        from github import Auth, Github

        return Github(auth=Auth.Token(self._token), base_url=self.api_url, timeout=20)

    def _repo(self, full_name: str):
        if full_name not in self._repo_cache:
            from github import GithubException

            try:
                self._repo_cache[full_name] = self._github().get_repo(full_name)
            except GithubException as exc:
                raise GitHubError(f"cannot access {full_name}: {exc.data}") from exc
        return self._repo_cache[full_name]

    def _client(self) -> httpx.Client:
        return httpx.Client(
            timeout=30,
            follow_redirects=True,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": "ci-triage-agent/0.1",
            },
        )

    def _request(self, client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                response = client.request(method, url, **kwargs)
            except httpx.HTTPError as exc:
                last_error = exc
                time.sleep(2**attempt)
                continue
            if response.status_code in {429, 500, 502, 503, 504} and attempt < 2:
                retry_after = response.headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else 2**attempt
                time.sleep(min(delay, 30))
                continue
            return response
        raise GitHubError(f"request to {url} failed: {last_error}")

    # -- context -----------------------------------------------------------

    def load_failure_context(self, repo: str, run_id: int) -> FailureContext:
        from github import GithubException

        repository = self._repo(repo)
        try:
            run = repository.get_workflow_run(run_id)
            failed_jobs = []
            for job in run.jobs():
                if job.conclusion in {"failure", "timed_out", "cancelled"}:
                    failed_jobs.append(job.name)
        except GithubException as exc:
            raise GitHubError(f"cannot read workflow run {run_id}: {exc.data}") from exc

        pr_number = None
        pr_title = None
        changed_files: list[ChangedFile] = []
        diff_text = None

        for reference in getattr(run, "pull_requests", []) or []:
            number = getattr(reference, "number", None)
            if number:
                pr_number = int(number)
                break

        if pr_number:
            try:
                pr = repository.get_pull(pr_number)
                pr_title = pr.title
                changed_files = [
                    ChangedFile(
                        filename=item.filename,
                        status=item.status,
                        additions=item.additions,
                        deletions=item.deletions,
                    )
                    for item in pr.get_files()
                ]
            except GithubException:
                # A closed or deleted PR must not break triage of the run itself.
                pass
            diff_text = self._pull_request_diff(repo, pr_number)

        raw_log = self._download_logs(repo, run_id)

        return FailureContext(
            repo=repo,
            run_id=run_id,
            workflow_name=run.name or "unknown",
            conclusion=run.conclusion or "failure",
            branch=run.head_branch or "",
            head_sha=run.head_sha or "",
            html_url=run.html_url,
            pr_number=pr_number,
            pr_title=pr_title,
            failed_jobs=failed_jobs,
            changed_files=changed_files,
            log_excerpt=trim_log(raw_log, max_chars=12_000),
            diff=diff_text,
        )

    def _download_logs(self, repo: str, run_id: int) -> str:
        url = f"{self.api_url}/repos/{repo}/actions/runs/{run_id}/logs"
        with self._client() as client:
            response = self._request(client, "GET", url)
        if response.status_code == 410:
            raise GitHubError(f"logs for run {run_id} have expired")
        if response.status_code == 404:
            raise GitHubError(f"run {run_id} not found in {repo}")
        if response.status_code >= 400:
            raise GitHubError(f"log download failed with {response.status_code}")

        content = response.content
        if content[:2] == b"PK":
            try:
                with zipfile.ZipFile(io.BytesIO(content)) as archive:
                    parts = []
                    for name in sorted(archive.namelist()):
                        if name.endswith("/"):
                            continue
                        parts.append(f"===== {name} =====\n{archive.read(name).decode('utf-8', 'replace')}")
                    return "\n".join(parts)
            except zipfile.BadZipFile as exc:
                raise GitHubError("workflow log archive is not readable") from exc
        return content.decode("utf-8", "replace")

    def _pull_request_diff(self, repo: str, number: int) -> str | None:
        url = f"{self.api_url}/repos/{repo}/pulls/{number}"
        with self._client() as client:
            response = self._request(
                client, "GET", url, headers={"Accept": "application/vnd.github.v3.diff"}
            )
        if response.status_code >= 400:
            return None
        return response.text[:200_000]

    def materialize_workspace(self, context: FailureContext) -> Path:
        import tarfile
        import tempfile

        ref = context.head_sha or context.branch
        url = f"{self.api_url}/repos/{context.repo}/tarball/{ref}"
        with self._client() as client:
            response = self._request(client, "GET", url)
        if response.status_code >= 400:
            raise GitHubError(f"cannot download repository archive: {response.status_code}")

        destination = Path(tempfile.mkdtemp(prefix="ci-triage-src-"))
        with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
            try:
                archive.extractall(destination, filter="data")
            except TypeError:  # pragma: no cover - Python < 3.12
                archive.extractall(destination)
        children = [child for child in destination.iterdir() if child.is_dir()]
        if len(children) == 1:
            return children[0]
        return destination

    # -- reads -------------------------------------------------------------

    def read_file(self, repo: str, path: str, ref: str) -> str:
        from github import GithubException

        repository = self._repo(repo)
        try:
            contents = repository.get_contents(path, ref=ref)
        except GithubException as exc:
            raise GitHubError(f"cannot read {path}: {exc.data}") from exc
        if isinstance(contents, list):
            raise GitHubError(f"{path} is a directory")
        if contents.size and contents.size > MAX_FILE_BYTES:
            raise GitHubError(f"{path} is too large to inspect ({contents.size} bytes)")
        return contents.decoded_content.decode("utf-8", "replace")

    def _tree(self, repo: str, ref: str) -> list[str]:
        key = (repo, ref)
        if key in self._tree_cache:
            return self._tree_cache[key]
        from github import GithubException

        repository = self._repo(repo)
        try:
            tree = repository.get_git_tree(ref, recursive=True)
        except GithubException as exc:
            raise GitHubError(f"cannot list repository tree: {exc.data}") from exc
        paths = [entry.path for entry in tree.tree if entry.type == "blob"]
        self._tree_cache[key] = paths
        return paths

    def search_files(self, repo: str, ref: str, query: str, limit: int = 5) -> list[str]:
        needle = query.lower().strip()
        if not needle:
            return []
        candidates = [
            path
            for path in self._tree(repo, ref)
            if needle in path.lower() and not path.startswith((".github/", "node_modules/", "vendor/"))
        ]
        candidates.sort(key=lambda path: (path.count("/"), len(path)))
        return candidates[:limit]

    def find_comment(self, repo: str, issue_number: int, marker: str) -> str | None:
        """Return the URL of an earlier comment that carries ``marker``, if any.

        A pull request collects one comment per failed run otherwise, and a rerun
        would repeat the same diagnosis.
        """
        url = f"{self.api_url}/repos/{repo}/issues/{issue_number}/comments"
        with self._client() as client:
            response = self._request(client, "GET", url, params={"per_page": 100})
        if response.status_code >= 400:
            raise GitHubError(f"cannot read comments: {response.status_code}")
        for item in response.json():
            if marker in (item.get("body") or ""):
                return item.get("html_url")
        return None

    # -- writes ------------------------------------------------------------

    def post_comment(self, repo: str, issue_number: int, body: str) -> str:
        url = f"{self.api_url}/repos/{repo}/issues/{issue_number}/comments"
        with self._client() as client:
            response = self._request(client, "POST", url, json={"body": body})
        if response.status_code >= 400:
            raise GitHubError(
                f"comment failed with {response.status_code}: {response.text[:200]}"
            )
        return response.json().get("html_url", "")
