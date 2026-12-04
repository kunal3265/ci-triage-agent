"""The harvester, driven by a fake GitHub over httpx.MockTransport.

These tests pin the labelling rules: which run is treated as the fix, which file
counts as ground truth, and which pairs are skipped rather than guessed at. The
network is never touched.
"""

from __future__ import annotations

import io
import json
import sys
import zipfile
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "evals") not in sys.path:
    sys.path.insert(0, str(ROOT / "evals"))

import harvest  # noqa: E402


def _log_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "unit-tests/2_Run pytest.txt",
            "2026-11-18T09:14:06.8852402Z FAILED tests/test_pricing.py::test_rounds "
            "- assert 900 == 901\n2026-11-18T09:14:06.9Z 1 failed\n",
        )
    return buffer.getvalue()


FAILED_RUN = {
    "id": 4821, "name": "ci", "workflow_id": 11, "head_branch": "main",
    "head_sha": "aaa111", "conclusion": "failure",
    "created_at": "2026-11-18T09:14:00Z",
}
GREEN_RUN = {
    "id": 4822, "name": "ci", "workflow_id": 11, "head_branch": "main",
    "head_sha": "bbb222", "conclusion": "success",
    "created_at": "2026-11-18T11:00:00Z",
}
OTHER_WORKFLOW_GREEN = {
    "id": 4823, "name": "docs", "workflow_id": 99, "head_branch": "main",
    "head_sha": "ccc333", "conclusion": "success",
    "created_at": "2026-11-18T10:00:00Z",
}
COMPARE = {
    "files": [
        {"filename": "app/pricing.py", "status": "modified"},
        {"filename": "tests/test_pricing.py", "status": "modified"},
        {"filename": "docs/pricing.md", "status": "modified"},
    ]
}


def _handler(request: httpx.Request) -> httpx.Response:
    url = request.url
    if url.path.endswith("/actions/runs"):
        if url.params.get("status") == "failure":
            return httpx.Response(200, json={"workflow_runs": [FAILED_RUN]})
        return httpx.Response(200, json={"workflow_runs": [OTHER_WORKFLOW_GREEN, GREEN_RUN]})
    if "/compare/" in url.path:
        return httpx.Response(200, json=COMPARE)
    if url.path.endswith("/jobs"):
        return httpx.Response(200, json={"jobs": [
            {"name": "unit-tests (3.12)", "conclusion": "failure"},
            {"name": "lint", "conclusion": "success"},
        ]})
    if url.path.endswith("/logs"):
        return httpx.Response(200, content=_log_zip())
    return httpx.Response(404, json={"message": "not found", "path": str(url)})


@pytest.fixture
def fake_github() -> harvest.GitHub:
    client = httpx.Client(transport=httpx.MockTransport(_handler))
    return harvest.GitHub("ghp_dummy", client=client)


def test_next_green_run_of_the_same_workflow_becomes_the_label(fake_github) -> None:
    harvester = harvest.Harvester(["acme/pricing-service"], fake_github, per_repo=5)

    cases = harvester.collect()

    assert len(cases) == 1
    case = cases[0]
    assert case["run_id"] == 4821
    assert case["failed_sha"] == "aaa111"
    assert case["fixed_sha"] == "bbb222", "a green run of another workflow is not the fix"
    assert case["branch"] == "main"
    assert case["category"] == "logic"
    assert case["failing_jobs"] == ["unit-tests (3.12)"]
    assert case["ground_truth_files"] == ["app/pricing.py"]
    assert case["ground_truth_test_files"] == ["tests/test_pricing.py"]
    assert "tests/test_pricing.py::test_rounds" in case["ground_truth_tests"]


def test_documentation_changes_are_not_ground_truth(fake_github) -> None:
    harvester = harvest.Harvester(["acme/pricing-service"], fake_github)
    case = harvester.collect()[0]

    assert "docs/pricing.md" not in case["ground_truth_files"]
    assert "docs/pricing.md" not in case["ground_truth_test_files"]


def test_runs_without_a_later_green_build_are_skipped(fake_github) -> None:
    class NoGreen(harvest.GitHub):
        def json(self, url: str, **kwargs):  # type: ignore[override]
            if url.endswith("/actions/runs"):
                if kwargs.get("params", {}).get("status") == "failure":
                    return {"workflow_runs": [FAILED_RUN]}
                return {"workflow_runs": []}
            raise AssertionError(f"unexpected call to {url}")

    harvester = harvest.Harvester(["acme/pricing-service"], NoGreen("ghp_dummy"))

    assert harvester.collect() == []
    assert harvester.skipped[0]["reason"] == "no green run afterwards"


def test_large_refactors_are_skipped(monkeypatch, fake_github) -> None:
    monkeypatch.setattr(harvest, "MAX_COMPARE_FILES", 2)
    harvester = harvest.Harvester(["acme/pricing-service"], fake_github)

    assert harvester.collect() == []
    assert "refactor" in harvester.skipped[0]["reason"]


def test_missing_logs_still_produce_a_case(fake_github, monkeypatch) -> None:
    original = fake_github.raw

    def gone(url: str, **kwargs):
        raise harvest.HarvestError("GET failed with 410")

    monkeypatch.setattr(fake_github, "raw", gone)
    harvester = harvest.Harvester(["acme/pricing-service"], fake_github)

    cases = harvester.collect()

    assert len(cases) == 1
    assert cases[0]["ground_truth_tests"] == [], "expired logs must not lose the case"
    assert cases[0]["ground_truth_files"] == ["app/pricing.py"]
    assert original is not None


def test_dataset_file_is_written(monkeypatch, tmp_path: Path, capsys) -> None:
    client = httpx.Client(transport=httpx.MockTransport(_handler))
    real_github = harvest.GitHub
    monkeypatch.setattr(harvest, "GitHub", lambda token: real_github("ghp_dummy", client=client))
    out = tmp_path / "cases.json"

    code = harvest.main(["--repo", "acme/pricing-service", "--token", "ghp_dummy", "--out", str(out)])

    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert len(payload["cases"]) == 1
    assert payload["repos"] == ["acme/pricing-service"]
    assert "wrote 1 case" in capsys.readouterr().out


def test_a_token_is_required(monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    with pytest.raises(SystemExit) as excinfo:
        harvest.main(["--repo", "acme/pricing-service", "--out", "ignored.json"])

    assert "GITHUB_TOKEN" in str(excinfo.value.code)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_pricing.py", True),
        ("app/test_helpers.py", True),
        ("src/cart.test.ts", True),
        ("app/pricing.py", False),
        ("README.md", False),
    ],
)
def test_test_path_detection(path: str, expected: bool) -> None:
    assert harvest.is_test_path(path) is expected
