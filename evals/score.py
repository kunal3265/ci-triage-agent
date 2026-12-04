#!/usr/bin/env python3
"""Score triage reports against a harvested dataset.

Three numbers decide whether the agent is useful, and they are not the same thing:

``verified_fix_rate``
    Share of evaluated cases where a patch was produced and the suite went green.
    Can be inflated by a narrow fix, so it must be read next to the next metric.

``file_location_accuracy``
    Of the verified runs, the share whose patch touched at least one file that the
    real fixing commit touched. This is the "did it fix the right thing" check.

``false_verified_rate``
    Of the verified runs, the share whose patch touched nothing the real fix
    touched — green suite, wrong place. This is the number that governs trust,
    because it is the failure mode a reviewer cannot see from the comment alone.

Usage::

    python evals/score.py --dataset evals/dataset/cases.json --reports reports

``reports/`` holds the JSON files written by ``TriageService``; cases without a
report are counted as `missing` rather than as failures, so a crashed run cannot
quietly improve or worsen the rates.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def normalise(path: str) -> str:
    """Strip diff prefixes and separators so paths compare across sources."""
    value = path.strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    if value.startswith(("a/", "b/")):
        value = value[2:]
    return value


def matches(candidate: str, truth: list[str]) -> bool:
    """True when ``candidate`` is one of ``truth`` (or lives inside it)."""
    path = normalise(candidate)
    for item in truth:
        target = normalise(item)
        if path == target or path.endswith("/" + target):
            return True
    return False


def load_dataset(path: Path) -> list[dict]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = payload.get("cases", payload if isinstance(payload, list) else [])
    if not cases:
        raise SystemExit(f"error: no cases in {path}")
    return cases


def load_reports(directory: Path) -> dict[tuple[str, int], dict]:
    """Index every TriageReport JSON in a directory by (repo, run_id)."""
    reports: dict[tuple[str, int], dict] = {}
    for path in sorted(Path(directory).glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        context = payload.get("context") or {}
        repo = context.get("repo")
        run_id = context.get("run_id")
        if not repo or not isinstance(run_id, int):
            continue
        reports[(repo, run_id)] = payload
    return reports


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def score_case(case: dict, report: dict | None) -> dict:
    """Evaluate one case; ``report`` is None when the run produced nothing."""
    truth = case.get("ground_truth_files", [])
    if report is None:
        return {
            "id": case.get("id"),
            "category": case.get("category", "unknown"),
            "state": "missing",
            "status": None,
            "located": None,
            "root_cause_located": None,
            "duration": 0.0,
            "cost": 0.0,
            "tokens": 0,
        }

    status = report.get("status")
    patch = report.get("patch") or {}
    touched = patch.get("files_touched") or []
    root_file = (report.get("root_cause") or {}).get("file")
    verified = status == "verified"

    return {
        "id": case.get("id"),
        "category": case.get("category", "unknown"),
        "state": "evaluated",
        "status": status,
        "verified": verified,
        "located": any(matches(item, truth) for item in touched) if truth else None,
        "root_cause_located": matches(root_file, truth) if root_file and truth else None,
        "duration": float(report.get("duration_seconds") or 0.0),
        "cost": float(report.get("estimated_cost_usd") or 0.0),
        "tokens": int(report.get("total_tokens") or 0),
    }


def score(cases: list[dict], reports: dict[tuple[str, int], dict]) -> dict:
    rows = [score_case(case, reports.get((case.get("repo"), case.get("run_id")))) for case in cases]
    evaluated = [row for row in rows if row["state"] == "evaluated"]
    verified = [row for row in evaluated if row.get("verified")]
    located = [row for row in verified if row.get("located")]
    mislocated = [row for row in verified if row.get("located") is False]

    def summarise(subset: list[dict]) -> dict:
        sub_verified = [row for row in subset if row.get("verified")]
        sub_located = [row for row in sub_verified if row.get("located")]
        sub_mislocated = [row for row in sub_verified if row.get("located") is False]
        return {
            "cases": len(subset),
            "verified": len(sub_verified),
            "verified_fix_rate": _rate(len(sub_verified), len(subset)),
            "file_location_accuracy": _rate(len(sub_located), len(sub_verified)),
            "false_verified_rate": _rate(len(sub_mislocated), len(sub_verified)),
        }

    categories: dict[str, dict] = {}
    for name in sorted({row["category"] for row in rows}):
        categories[name] = summarise([row for row in evaluated if row["category"] == name])

    # Root-cause accuracy only counts cases that have a ground-truth file: a case with
    # nothing to point at says nothing about whether the file was found.
    located_rows = [row for row in evaluated if row.get("root_cause_located") is not None]
    verified_or_mislocated = len(located) + len(mislocated)
    return {
        "cases": len(rows),
        "evaluated": len(evaluated),
        "missing": len(rows) - len(evaluated),
        "verified": len(verified),
        "verified_fix_rate": _rate(len(verified), len(evaluated)),
        "file_location_accuracy": _rate(len(located), verified_or_mislocated),
        "false_verified_rate": _rate(len(mislocated), verified_or_mislocated),
        "root_cause_accuracy": _rate(
            sum(1 for row in located_rows if row.get("root_cause_located")), len(located_rows)
        ),
        "status_counts": {
            status: sum(1 for row in evaluated if row.get("status") == status)
            for status in ("verified", "unverified", "no_patch", "rejected", "skipped")
        },
        "total_cost_usd": round(sum(row["cost"] for row in evaluated), 4),
        "mean_duration_seconds": round(
            sum(row["duration"] for row in evaluated) / len(evaluated), 2
        ) if evaluated else 0.0,
        "categories": categories,
        "rows": rows,
    }


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def render_markdown(result: dict, dataset_path: str) -> str:
    lines = [
        "## Dataset evaluation",
        "",
        f"- Dataset: `{dataset_path}`",
        f"- Cases: {result['cases']} ({result['evaluated']} evaluated, {result['missing']} missing)",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Verified fix rate | {_percent(result['verified_fix_rate'])} |",
        f"| File-location accuracy | {_percent(result['file_location_accuracy'])} |",
        f"| False-verified rate | {_percent(result['false_verified_rate'])} |",
        f"| Root-cause file accuracy | {_percent(result['root_cause_accuracy'])} |",
        f"| Mean duration | {result['mean_duration_seconds']} s |",
        f"| Total cost | ${result['total_cost_usd']:.4f} |",
        "",
        "| Category | Cases | Verified | Verified fix rate | Location accuracy | False-verified |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for name, stats in result["categories"].items():
        lines.append(
            f"| {name} | {stats['cases']} | {stats['verified']} | "
            f"{_percent(stats['verified_fix_rate'])} | {_percent(stats['file_location_accuracy'])} | "
            f"{_percent(stats['false_verified_rate'])} |"
        )

    lines += [
        "",
        "| Case | Category | Status | Patch hit the fix | Duration |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in result["rows"]:
        hit = {True: "yes", False: "NO", None: "-"}[row.get("located")]
        lines.append(
            f"| {row['id']} | {row['category']} | {row.get('status') or 'missing'} | {hit} | "
            f"{row['duration']:.1f}s |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score triage reports against a dataset")
    parser.add_argument("--dataset", default=str(ROOT / "evals" / "dataset" / "cases.json"))
    parser.add_argument("--reports", default="reports")
    parser.add_argument("--out", default=str(ROOT / "evals" / "results" / "dataset.md"))
    parser.add_argument("--json", action="store_true", help="print the metrics as JSON")
    parser.add_argument("--min-cases", type=int, default=1,
                        help="exit non-zero below this many evaluated cases")
    args = parser.parse_args(argv)

    dataset_path = Path(args.dataset)
    if not dataset_path.is_file():
        print(f"error: dataset not found: {dataset_path}\n"
              "hint: build one with evals/harvest.py (needs GITHUB_TOKEN)", file=sys.stderr)
        return 2

    cases = load_dataset(dataset_path)
    reports = load_reports(Path(args.reports))
    result = score(cases, reports)

    if args.json:
        print(json.dumps({k: v for k, v in result.items() if k != "rows"}, indent=2))
    else:
        markdown = render_markdown(result, str(dataset_path))
        print(markdown)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(markdown, encoding="utf-8")
        print(f"written to {out}")

    if result["evaluated"] < args.min_cases:
        print(
            f"error: only {result['evaluated']} evaluated case(s), minimum is {args.min_cases}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
