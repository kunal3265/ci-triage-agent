"""The scoring maths, checked against a hand-built dataset and reports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "evals") not in sys.path:
    sys.path.insert(0, str(ROOT / "evals"))

import score as scoring  # noqa: E402


CASES = [
    {
        "id": "acme__a-1", "repo": "acme/a", "run_id": 1, "category": "logic",
        "ground_truth_files": ["app/pricing.py"],
    },
    {
        "id": "acme__a-2", "repo": "acme/a", "run_id": 2, "category": "logic",
        "ground_truth_files": ["app/pagination.py"],
    },
    {
        "id": "acme__b-3", "repo": "acme/b", "run_id": 3, "category": "flaky",
        "ground_truth_files": [],
    },
    {
        "id": "acme__b-4", "repo": "acme/b", "run_id": 4, "category": "dependency",
        "ground_truth_files": ["requirements.txt"],
    },
]


def _report(repo: str, run_id: int, status: str, files: list[str], root: str | None) -> dict:
    return {
        "context": {"repo": repo, "run_id": run_id},
        "status": status,
        "patch": {"files_touched": files} if files else None,
        "root_cause": {"file": root},
        "duration_seconds": 2.0,
        "estimated_cost_usd": 0.01,
        "total_tokens": 100,
    }


@pytest.fixture
def reports_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "reports"
    directory.mkdir()
    payloads = [
        # Correct file, verified.
        _report("acme/a", 1, "verified", ["app/pricing.py"], "app/pricing.py"),
        # Green suite but the fix is somewhere else: the dangerous case.
        _report("acme/a", 2, "verified", ["app/util.py"], "app/util.py"),
        # Identified the cause, did not propose a patch.
        _report("acme/b", 3, "no_patch", [], "app/queue.py"),
        # No report file at all for run 4: counted as missing.
    ]
    for index, payload in enumerate(payloads):
        (directory / f"report-{index}.json").write_text(json.dumps(payload), encoding="utf-8")
    (directory / "not-a-report.json").write_text("{}", encoding="utf-8")
    return directory


def test_rates_are_computed_from_evaluated_cases(reports_dir: Path) -> None:
    reports = scoring.load_reports(reports_dir)
    assert len(reports) == 3, "files without a context are ignored"

    result = scoring.score(CASES, reports)

    assert result["cases"] == 4
    assert result["evaluated"] == 3
    assert result["missing"] == 1
    assert result["verified"] == 2
    assert result["verified_fix_rate"] == pytest.approx(round(2 / 3, 4))
    assert result["file_location_accuracy"] == 0.5
    assert result["false_verified_rate"] == 0.5
    # run 1 hit, run 2 missed, run 3 has no ground truth and is excluded
    assert result["root_cause_accuracy"] == 0.5
    assert result["status_counts"]["verified"] == 2
    assert result["status_counts"]["no_patch"] == 1


def test_case_without_ground_truth_is_not_counted_as_a_miss() -> None:
    report = _report("acme/b", 3, "verified", ["app/queue.py"], "app/queue.py")
    row = scoring.score_case(CASES[2], report)
    assert row["located"] is None

    result = scoring.score([CASES[2]], {("acme/b", 3): report})
    assert result["verified"] == 1
    assert result["file_location_accuracy"] is None, "no ground truth, no accuracy claim"
    assert result["false_verified_rate"] is None


def test_missing_reports_do_not_count_as_verified() -> None:
    result = scoring.score([CASES[3]], {})
    assert result["verified"] == 0
    assert result["evaluated"] == 0
    assert result["missing"] == 1
    assert result["verified_fix_rate"] is None, "no evaluated case, no rate to report"


@pytest.mark.parametrize(
    ("candidate", "truth", "expected"),
    [
        ("app/pricing.py", ["app/pricing.py"], True),
        ("b/app/pricing.py", ["app/pricing.py"], True),
        ("./app/pricing.py", ["app/pricing.py"], True),
        ("app\\pricing.py", ["app/pricing.py"], True),
        ("app/other.py", ["app/pricing.py"], False),
        ("src/app/pricing.py", ["app/pricing.py"], True),
        ("app/pricing.py.bak", ["app/pricing.py"], False),
    ],
)
def test_path_matching(candidate: str, truth: list[str], expected: bool) -> None:
    assert scoring.matches(candidate, truth) is expected


def test_markdown_report_contains_the_headline_numbers(reports_dir: Path) -> None:
    result = scoring.score(CASES, scoring.load_reports(reports_dir))
    markdown = scoring.render_markdown(result, "cases.json")

    assert "| Verified fix rate | 66.7% |" in markdown
    assert "| File-location accuracy | 50.0% |" in markdown
    assert "| False-verified rate | 50.0% |" in markdown
    assert "| acme__a-2 | logic | verified | NO |" in markdown
    assert "missing" in markdown


def test_cli_refuses_to_score_a_missing_dataset(tmp_path: Path, capsys) -> None:
    code = scoring.main(["--dataset", str(tmp_path / "nope.json")])
    assert code == 2
    assert "harvest.py" in capsys.readouterr().err


def test_cli_writes_the_table(tmp_path: Path, reports_dir: Path, capsys) -> None:
    dataset = tmp_path / "cases.json"
    dataset.write_text(json.dumps({"cases": CASES}), encoding="utf-8")
    out = tmp_path / "dataset.md"

    code = scoring.main([
        "--dataset", str(dataset), "--reports", str(reports_dir), "--out", str(out),
    ])

    assert code == 0
    assert out.is_file()
    assert "Dataset evaluation" in out.read_text(encoding="utf-8")
    assert "66.7%" in capsys.readouterr().out
