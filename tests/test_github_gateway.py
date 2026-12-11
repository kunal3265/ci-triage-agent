"""The GitHub gateway's read-only surface.

The safety claim in the README is that a prompt injection cannot make the agent
change a repository, because no such method exists. These tests hold that claim
to the code rather than to the prose.
"""

from __future__ import annotations

import pytest

from ci_triage.github_gateway import GitHubError, GitHubService


def test_a_token_is_required() -> None:
    with pytest.raises(GitHubError, match="GITHUB_TOKEN"):
        GitHubService("")


@pytest.mark.parametrize(
    "method",
    [
        "push",
        "commit",
        "merge",
        "create_branch",
        "create_pull_request",
        "update_file",
        "create_file",
        "delete_file",
        "update_ref",
        "create_ref",
        "approve",
        "add_label",
        "close",
        "dispatch_workflow",
        "create_issue",
    ],
)
def test_no_write_method_exists_beyond_commenting(method: str) -> None:
    assert not hasattr(GitHubService, method), (
        f"{method} would widen what a prompt-injected agent can do"
    )


def test_the_only_write_is_posting_a_comment() -> None:
    writes = {
        name
        for name, value in vars(GitHubService).items()
        if callable(value) and not name.startswith("_")
    }
    assert writes == {
        "load_failure_context",
        "materialize_workspace",
        "read_file",
        "search_files",
        "find_comment",
        "post_comment",
    }


def test_post_comment_targets_the_issues_comments_endpoint(monkeypatch) -> None:
    service = GitHubService("ghp_dummy_token_value_1234567890", "https://api.github.com")

    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 201

        def json(self) -> dict[str, str]:
            return {"html_url": "https://github.com/acme/app/pull/87#issuecomment-1"}

    class FakeClient:
        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def request(self, method: str, url: str, **kwargs):
            captured.update({"method": method, "url": url, "kwargs": kwargs})
            return FakeResponse()

    monkeypatch.setattr(service, "_client", lambda: FakeClient())

    url = service.post_comment("acme/app", 87, "body")

    assert captured["method"] == "POST"
    assert captured["url"] == "https://api.github.com/repos/acme/app/issues/87/comments"
    assert captured["kwargs"] == {"json": {"body": "body"}}
    assert url.endswith("#issuecomment-1")


def test_find_comment_returns_an_earlier_triage_comment(monkeypatch) -> None:
    service = GitHubService("ghp_dummy_token_value_1234567890", "https://api.github.com")
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def json(self) -> list[dict[str, str]]:
            return [
                {"body": "looks unrelated", "html_url": "https://example.test/1"},
                {
                    "body": "<!-- ci-triage-agent -->\n## CI triage",
                    "html_url": "https://example.test/2",
                },
            ]

    class FakeClient:
        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def request(self, method: str, url: str, **kwargs):
            captured.update({"method": method, "url": url, "kwargs": kwargs})
            return FakeResponse()

    monkeypatch.setattr(service, "_client", lambda: FakeClient())

    url = service.find_comment("acme/app", 87, "<!-- ci-triage-agent -->")

    assert url == "https://example.test/2"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://api.github.com/repos/acme/app/issues/87/comments"


def test_find_comment_reports_nothing_when_there_is_no_match(monkeypatch) -> None:
    service = GitHubService("ghp_dummy_token_value_1234567890")

    class FakeResponse:
        status_code = 200

        def json(self) -> list[dict[str, str]]:
            return [{"body": "looks unrelated", "html_url": "https://example.test/1"}]

    class FakeClient:
        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def request(self, method: str, url: str, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(service, "_client", lambda: FakeClient())

    assert service.find_comment("acme/app", 87, "<!-- ci-triage-agent -->") is None


def test_expired_logs_are_reported_clearly(monkeypatch) -> None:
    service = GitHubService("ghp_dummy_token_value_1234567890")

    class FakeResponse:
        status_code = 410
        content = b""

    class FakeClient:
        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def request(self, *_: object, **__: object) -> FakeResponse:
            return FakeResponse()

    monkeypatch.setattr(service, "_client", lambda: FakeClient())

    with pytest.raises(GitHubError, match="expired"):
        service._download_logs("acme/app", 4821)
