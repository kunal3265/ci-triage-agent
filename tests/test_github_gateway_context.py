"""The live GitHub read path, driven through fake PyGithub and HTTP objects.

These are the calls a real run makes first: assemble the failure context, decode
the zipped log bundle, fetch the PR diff and unpack the tarball that the patch is
verified against. They need no token, so they run in CI.
"""

from __future__ import annotations

import io
import tarfile
import zipfile
from types import SimpleNamespace

import pytest

from ci_triage.github_gateway import GitHubError, GitHubService
from ci_triage.models import FailureContext

FAILED_LINE = (
    "2026-11-18T09:14:06.8852402Z FAILED "
    "tests/test_pricing.py::test_apply_discount_rounds_to_nearest_cent - assert 900 == 901"
)
DIFF = (
    "diff --git a/app/pricing.py b/app/pricing.py\n"
    "--- a/app/pricing.py\n"
    "+++ b/app/pricing.py\n"
    "@@ -11,1 +11,1 @@\n"
    "-    return int(amount_cents * (1 - percent / 100))\n"
    "+    return round(amount_cents * (1 - percent / 100))\n"
)


class FakeRun:
    def __init__(self, *, pull_requests: list | None = None) -> None:
        self.name = "ci"
        self.conclusion = "failure"
        self.head_branch = "fix/quote-rounding"
        self.head_sha = "9f2c1ab7d3e4f50617283940a5b6c7d8e9f0011235"
        self.html_url = "https://github.com/acme/pricing-service/actions/runs/4821"
        self.pull_requests = pull_requests if pull_requests is not None else [SimpleNamespace(number=87)]

    def jobs(self) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(name="unit-tests (3.12)", conclusion="failure"),
            SimpleNamespace(name="lint", conclusion="success"),
        ]


class FakePull:
    title = "Switch cent totals to integer arithmetic"

    def __init__(self) -> None:
        self.calls = 0

    def get_files(self) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(filename="app/pricing.py", status="modified", additions=12, deletions=3),
            SimpleNamespace(filename="tests/test_pricing.py", status="modified", additions=18, deletions=0),
        ]


class FakeRepo:
    def __init__(self, run: FakeRun | None = None) -> None:
        self.run = run or FakeRun()
        self.pull = FakePull()

    def get_workflow_run(self, run_id: int) -> FakeRun:
        assert run_id == 4821
        return self.run

    def get_pull(self, number: int) -> FakePull:
        assert number == 87
        return self.pull

    def get_git_tree(self, ref: str, recursive: bool = True) -> SimpleNamespace:
        return SimpleNamespace(
            tree=[
                SimpleNamespace(path="app/pricing.py", type="blob"),
                SimpleNamespace(path="tests/test_pricing.py", type="blob"),
                SimpleNamespace(path="app/__init__.py", type="blob"),
                SimpleNamespace(path=".github/workflows/ci.yml", type="blob"),
                SimpleNamespace(path="app", type="tree"),
            ]
        )

    def get_contents(self, path: str, ref: str | None = None):
        if path == "app":
            return [SimpleNamespace(name="pricing.py")]
        return SimpleNamespace(
            size=18,
            decoded_content=b"def apply_discount():\n",
        )


class FakeResponse:
    def __init__(self, *, status_code: int = 200, content: bytes = b"", text: str = "") -> None:
        self.status_code = status_code
        self.content = content
        self.text = text

    def json(self) -> dict[str, str]:
        return {"html_url": "https://github.com/acme/pricing-service/pull/87#issuecomment-1"}


class FakeClient:
    def __init__(self, responses: dict[str, FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str]] = []

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((method, url))
        for fragment, response in self.responses.items():
            if fragment in url:
                return response
        return FakeResponse(status_code=404, text="not found")


def _log_zip(lines: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("unit-tests/1_Set up job.txt", "setup finished\n")
        archive.writestr("unit-tests/2_Run pytest.txt", lines)
    return buffer.getvalue()


def _tarball() -> bytes:
    payload = b"def apply_discount(amount_cents, percent):\n    return 1\n"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("acme-pricing-service-9f2c1ab/app/pricing.py")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


@pytest.fixture
def service(monkeypatch) -> GitHubService:
    instance = GitHubService("ghp_dummy_token_value_1234567890", "https://api.github.com")
    repo = FakeRepo()
    monkeypatch.setattr(instance, "_github", lambda: SimpleNamespace(get_repo=lambda name: repo))
    monkeypatch.setattr(
        instance,
        "_client",
        lambda: FakeClient(
            {
                "/logs": FakeResponse(content=_log_zip(FAILED_LINE + "\n1 failed, 9 passed\n")),
                "/pulls/87": FakeResponse(text=DIFF),
            }
        ),
    )
    instance.fake_repo = repo  # type: ignore[attr-defined]
    return instance


def test_context_assembles_run_pr_jobs_logs_and_diff(service: GitHubService) -> None:
    context = service.load_failure_context("acme/pricing-service", 4821)

    assert context.repo == "acme/pricing-service"
    assert context.workflow_name == "ci"
    assert context.conclusion == "failure"
    assert context.branch == "fix/quote-rounding"
    assert context.short_sha == "9f2c1ab"
    assert context.pr_number == 87
    assert context.pr_title == "Switch cent totals to integer arithmetic"
    assert context.failed_jobs == ["unit-tests (3.12)"], "only failing jobs are listed"
    assert [item.filename for item in context.changed_files] == [
        "app/pricing.py",
        "tests/test_pricing.py",
    ]
    # The zipped log bundle is decoded, both parts kept, and the failure survives
    # trimming with its Actions timestamp stripped.
    assert "2_Run pytest.txt" in context.log_excerpt
    assert "tests/test_pricing.py::test_apply_discount_rounds_to_nearest_cent" in context.log_excerpt
    assert "2026-11-18T09:14" not in context.log_excerpt
    assert context.diff is not None and context.diff.startswith("diff --git")


def test_a_run_without_a_pull_request_still_produces_a_context(monkeypatch) -> None:
    instance = GitHubService("ghp_dummy_token_value_1234567890")
    repo = FakeRepo(FakeRun(pull_requests=[]))
    monkeypatch.setattr(instance, "_github", lambda: SimpleNamespace(get_repo=lambda name: repo))
    client = FakeClient({"/logs": FakeResponse(content=_log_zip(FAILED_LINE))})
    monkeypatch.setattr(instance, "_client", lambda: client)

    context = instance.load_failure_context("acme/pricing-service", 4821)

    assert context.pr_number is None
    assert context.diff is None
    assert context.changed_files == []
    assert not any("/pulls/" in url for _, url in client.calls), "no PR, no diff request"


def test_missing_logs_are_reported_as_not_found(monkeypatch) -> None:
    instance = GitHubService("ghp_dummy_token_value_1234567890")
    repo = FakeRepo()
    monkeypatch.setattr(instance, "_github", lambda: SimpleNamespace(get_repo=lambda name: repo))
    monkeypatch.setattr(instance, "_client", lambda: FakeClient({"/logs": FakeResponse(status_code=404)}))

    with pytest.raises(GitHubError, match="not found"):
        instance.load_failure_context("acme/pricing-service", 4821)


def test_workspace_is_unpacked_from_the_tarball(service: GitHubService, monkeypatch) -> None:
    monkeypatch.setattr(
        service, "_client", lambda: FakeClient({"/tarball/": FakeResponse(content=_tarball())})
    )
    context = FailureContext(
        repo="acme/pricing-service", run_id=4821, head_sha="9f2c1ab7d3e4f50617283940a5b6c7d8e9f0011235"
    )

    workspace = service.materialize_workspace(context)

    try:
        assert (workspace / "app" / "pricing.py").is_file()
        assert workspace.name == "acme-pricing-service-9f2c1ab", "the wrapping directory is stripped"
    finally:
        import shutil

        shutil.rmtree(workspace.parent, ignore_errors=True)


def test_search_ranks_shallow_paths_and_hides_workflows(service: GitHubService) -> None:
    matches = service.search_files("acme/pricing-service", "9f2c1ab", "pricing")
    assert matches == ["app/pricing.py", "tests/test_pricing.py"]

    assert service.search_files("acme/pricing-service", "9f2c1ab", "ci.yml") == []


def test_read_file_rejects_directories(service: GitHubService) -> None:
    with pytest.raises(GitHubError, match="directory"):
        service.read_file("acme/pricing-service", "app", "9f2c1ab")


def test_comment_failure_surfaces_the_status(service: GitHubService, monkeypatch) -> None:
    monkeypatch.setattr(
        service, "_client", lambda: FakeClient({"/comments": FakeResponse(status_code=422, text="nope")})
    )
    with pytest.raises(GitHubError, match="422"):
        service.post_comment("acme/pricing-service", 87, "body")
