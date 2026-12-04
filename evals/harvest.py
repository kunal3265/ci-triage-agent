#!/usr/bin/env python3
"""Harvest an evaluation dataset from public GitHub Actions failures.

The unit of a real evaluation is not "a repository" but "a failure that somebody
fixed". For each failed run this script looks for the next successful run of the
same workflow on the same branch, and treats the diff between the two head
commits as the ground truth: that is the change which made CI green again.

The result is a JSON dataset the scoring harness reads:

    python evals/harvest.py --repo pallets/flask --repo psf/requests \\
        --per-repo 5 --out evals/dataset/cases.json

Needs a token: ``GITHUB_TOKEN`` or ``--token``. Search over public repositories
still requires an authenticated request, and reading Actions logs needs
``actions:read``. ``--dry-run`` checks the credential and prints the plan without
writing anything.

Caveats worth keeping in mind when reading the numbers it produces:

* a later green run does not prove the diff is the *only* fix, or a good one;
* a force-push or a re-run of the same commit produces no diff and is skipped;
* repository-wide refactors show up as 50-file comparisons and are skipped.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:  # importable without an install
    sys.path.insert(0, str(ROOT / "src"))

from ci_triage.log_parser import extract_failing_tests  # noqa: E402

API = "https://api.github.com"
API_VERSION = "2022-11-28"
MAX_COMPARE_FILES = 60
MAX_LOG_BYTES = 8 * 1024 * 1024

DEPENDENCY_FILES = {
    "requirements.txt", "requirements.in", "pyproject.toml", "poetry.lock",
    "Pipfile", "Pipfile.lock", "package.json", "package-lock.json", "yarn.lock",
    "pnpm-lock.yaml", "go.mod", "go.sum", "Cargo.toml", "Cargo.lock",
}
DOC_OR_ASSET_SUFFIXES = (
    ".md", ".rst", ".txt", ".adoc", ".png", ".jpg", ".jpeg", ".gif", ".svg",
    ".ico", ".webp", ".po", ".pot",
)
TEST_DIR_MARKERS = ("tests/", "test/", "__tests__/", "spec/", "specs/")


class HarvestError(RuntimeError):
    """The harvest could not continue (credential, rate limit or API shape)."""


def is_test_path(path: str) -> bool:
    """True for files that hold tests rather than the code under test."""
    if path.startswith(TEST_DIR_MARKERS):
        return True
    name = Path(path).name
    return name.startswith("test_") or name.endswith(("_test.py", ".test.js", ".test.ts",
                                                      ".spec.js", ".spec.ts"))


def is_documentation(path: str) -> bool:
    return path.lower().endswith(DOC_OR_ASSET_SUFFIXES)


def categorise(source_files: list[str], test_files: list[str]) -> str:
    """Classify a fixing commit so results can be reported per failure kind."""
    if source_files:
        if all(Path(item).name in DEPENDENCY_FILES for item in source_files):
            return "dependency"
        return "logic"
    if test_files:
        return "test_only"
    return "docs"


class GitHub:
    """Minimal authenticated reader with readable failure modes."""

    def __init__(self, token: str, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(
            timeout=30,
            follow_redirects=True,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": "ci-triage-agent/0.1",
            },
        )

    def close(self) -> None:
        self._client.close()

    def get(self, url: str, **kwargs) -> httpx.Response:
        response = self._client.get(url, **kwargs)
        if response.status_code == 403 and "rate limit" in response.text.lower():
            reset = response.headers.get("X-RateLimit-Reset", "?")
            raise HarvestError(
                f"GitHub rate limit reached (resets at {reset}). Wait, or use a token "
                "with a higher limit."
            )
        if response.status_code == 401:
            raise HarvestError("GitHub rejected the token (401). Check GITHUB_TOKEN.")
        return response

    def json(self, url: str, **kwargs) -> dict:
        response = self.get(url, **kwargs)
        if response.status_code >= 400:
            raise HarvestError(f"GET {url} failed with {response.status_code}: {response.text[:200]}")
        return response.json()

    def raw(self, url: str, **kwargs) -> bytes:
        response = self.get(url, **kwargs)
        if response.status_code >= 400:
            raise HarvestError(f"GET {url} failed with {response.status_code}")
        if len(response.content) > MAX_LOG_BYTES:
            raise HarvestError(f"log archive for {url} is larger than {MAX_LOG_BYTES} bytes")
        return response.content


class Harvester:
    """Turns failed runs into labelled evaluation cases."""

    def __init__(
        self,
        repos: list[str],
        github: GitHub,
        *,
        per_repo: int = 5,
        since_days: int = 120,
        fetch_logs: bool = True,
        include_docs: bool = False,
    ) -> None:
        self.repos = repos
        self.github = github
        self.per_repo = per_repo
        self.since_days = since_days
        self.fetch_logs = fetch_logs
        self.include_docs = include_docs
        self.skipped: list[dict[str, str]] = []

    # -- public ------------------------------------------------------------

    def collect(self) -> list[dict]:
        cases: list[dict] = []
        for repo in self.repos:
            found = self.collect_repo(repo)
            print(f"{repo}: {len(found)} case(s)")
            cases.extend(found)
        return cases

    def collect_repo(self, repo: str) -> list[dict]:
        cases: list[dict] = []
        for run in self._failed_runs(repo):
            if len(cases) >= self.per_repo:
                break
            case = self._case_for(repo, run)
            if case is not None:
                cases.append(case)
        return cases

    # -- API steps ---------------------------------------------------------

    def _failed_runs(self, repo: str) -> list[dict]:
        since = (datetime.now(timezone.utc) - timedelta(days=self.since_days)).date().isoformat()
        payload = self.github.json(
            f"{API}/repos/{repo}/actions/runs",
            params={"status": "failure", "per_page": 50, "created": f">={since}"},
        )
        return [run for run in payload.get("workflow_runs", []) if run.get("conclusion") == "failure"]

    def _next_green_run(self, repo: str, run: dict) -> dict | None:
        branch = run.get("head_branch")
        if not branch:
            return None
        payload = self.github.json(
            f"{API}/repos/{repo}/actions/runs",
            params={
                "branch": branch,
                "status": "success",
                "created": f">{run['created_at']}",
                "per_page": 30,
            },
        )
        candidates = [
            item
            for item in payload.get("workflow_runs", [])
            if item.get("workflow_id") == run.get("workflow_id")
            and item.get("head_sha") != run.get("head_sha")
        ]
        candidates.sort(key=lambda item: item["created_at"])
        return candidates[0] if candidates else None

    def _compare(self, repo: str, failed_sha: str, fixed_sha: str) -> list[dict]:
        payload = self.github.json(f"{API}/repos/{repo}/compare/{failed_sha}...{fixed_sha}")
        return list(payload.get("files", []))

    def _failing_jobs(self, repo: str, run_id: int) -> list[str]:
        try:
            payload = self.github.json(f"{API}/repos/{repo}/actions/runs/{run_id}/jobs")
        except HarvestError:
            return []
        return [
            job.get("name", "unknown")
            for job in payload.get("jobs", [])
            if job.get("conclusion") in {"failure", "timed_out"}
        ]

    def _failing_tests(self, repo: str, run_id: int) -> list[str]:
        if not self.fetch_logs:
            return []
        try:
            archive = self.github.raw(f"{API}/repos/{repo}/actions/runs/{run_id}/logs")
        except HarvestError:
            return []  # logs expire after 90 days; the case is still usable
        if archive[:2] != b"PK":
            return []
        try:
            with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
                text = "\n".join(
                    bundle.read(name).decode("utf-8", "replace")
                    for name in sorted(bundle.namelist())
                    if not name.endswith("/")
                )
        except zipfile.BadZipFile:
            return []
        return extract_failing_tests(text)[:20]

    # -- assembly ----------------------------------------------------------

    def _case_for(self, repo: str, run: dict) -> dict | None:
        run_id = run.get("id")
        failed_sha = run.get("head_sha")
        green = self._next_green_run(repo, run)
        if green is None:
            self.skipped.append({"repo": repo, "run_id": str(run_id), "reason": "no green run afterwards"})
            return None

        files = self._compare(repo, failed_sha, green["head_sha"])
        if not files:
            self.skipped.append({"repo": repo, "run_id": str(run_id), "reason": "empty comparison"})
            return None
        if len(files) > MAX_COMPARE_FILES:
            self.skipped.append(
                {"repo": repo, "run_id": str(run_id), "reason": f"{len(files)} files changed, treated as a refactor"}
            )
            return None

        changed = [item.get("filename", "") for item in files]
        source_files = [p for p in changed if not is_test_path(p) and not is_documentation(p)]
        test_files = [p for p in changed if is_test_path(p)]
        category = categorise(source_files, test_files)

        if category == "docs" or (category == "test_only" and not self.include_docs):
            self.skipped.append({"repo": repo, "run_id": str(run_id), "reason": f"no source change ({category})"})
            return None

        return {
            "id": f"{repo.replace('/', '__')}-{run_id}",
            "repo": repo,
            "run_id": run_id,
            "workflow": run.get("name") or "unknown",
            "workflow_id": run.get("workflow_id"),
            "branch": run.get("head_branch"),
            "failed_sha": failed_sha,
            "fixed_sha": green["head_sha"],
            "failed_at": run.get("created_at"),
            "fixed_at": green.get("created_at"),
            "category": category,
            "failing_jobs": self._failing_jobs(repo, run_id),
            "ground_truth_files": source_files,
            "ground_truth_test_files": test_files,
            "ground_truth_tests": self._failing_tests(repo, run_id),
            "change_size": len(changed),
        }


def _token(explicit: str | None) -> str:
    token = explicit or os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise SystemExit(
            "error: a GitHub token is required.\n"
            "  set GITHUB_TOKEN (classic PAT with public_repo and actions:read, or a\n"
            "  fine-grained token with Actions and Contents read access) and re-run."
        )
    return token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Harvest labelled CI-failure cases")
    parser.add_argument("--repo", action="append", default=[], help="owner/repo, repeatable")
    parser.add_argument("--repos-file", default=None, help="file with one owner/repo per line")
    parser.add_argument("--per-repo", type=int, default=5)
    parser.add_argument("--since-days", type=int, default=120)
    parser.add_argument("--token", default=None)
    parser.add_argument("--out", default=str(ROOT / "evals" / "dataset" / "cases.json"))
    parser.add_argument("--no-logs", action="store_true", help="skip log download (no failing-test labels)")
    parser.add_argument("--include-test-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="check the credential, write nothing")
    args = parser.parse_args(argv)

    repos = list(args.repo)
    if args.repos_file:
        repos += [
            line.strip()
            for line in Path(args.repos_file).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]
    if not repos:
        parser.error("at least one --repo (or --repos-file) is required")

    github = GitHub(_token(args.token))
    try:
        if args.dry_run:
            me = github.json(f"{API}/user")
            limit = github.json(f"{API}/rate_limit").get("resources", {}).get("core", {})
            print(f"authenticated as {me.get('login')}")
            print(f"core quota: {limit.get('remaining')}/{limit.get('limit')} left")
            print(f"would harvest {args.per_repo} case(s) per repo from: {', '.join(repos)}")
            return 0

        harvester = Harvester(
            repos,
            github,
            per_repo=args.per_repo,
            since_days=args.since_days,
            fetch_logs=not args.no_logs,
            include_docs=args.include_test_only,
        )
        cases = harvester.collect()
    finally:
        github.close()

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "repos": repos,
        "per_repo": args.per_repo,
        "since_days": args.since_days,
        "cases": cases,
        "skipped": harvester.skipped,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    by_category: dict[str, int] = {}
    for case in cases:
        by_category[case["category"]] = by_category.get(case["category"], 0) + 1
    print(f"wrote {len(cases)} case(s) to {out}")
    print("by category:", ", ".join(f"{name}={count}" for name, count in sorted(by_category.items())) or "none")
    print(f"skipped {len(harvester.skipped)} run(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
